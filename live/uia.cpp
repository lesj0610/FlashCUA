// Native Windows UI Automation hit-testing inside a zoomed screen rectangle.
// Uses bounded ElementFromPoint sampling (never full-desktop TreeScope_Descendants
// walks) so standard Windows UI (tray icons, taskbar, menus, Excel ribbon, dialogs)
// reports exact element names and bounding boxes in ~10-40 ms while games, remote
// desktops, and custom canvases return quickly with zero elements.
#define WIN32_LEAN_AND_MEAN
#define NOMINMAX
#include <windows.h>
#include <ole2.h>
#include <uiautomation.h>
#include <wrl/client.h>

#include <algorithm>
#include <cmath>
#include <cstring>
#include <cwchar>
#include <string>
#include <vector>

using Microsoft::WRL::ComPtr;

namespace {

struct FoundElement {
    LONG left;
    LONG top;
    LONG right;
    LONG bottom;
    const char* kind;
    std::string name;
    const char* area = "window";
};

bool is_interactive_control(CONTROLTYPEID id) {
    switch (id) {
        case UIA_ButtonControlTypeId:
        case UIA_SplitButtonControlTypeId:
        case UIA_MenuItemControlTypeId:
        case UIA_TabItemControlTypeId:
        case UIA_ListItemControlTypeId:
        case UIA_TreeItemControlTypeId:
        case UIA_DataItemControlTypeId:
        case UIA_EditControlTypeId:
        case UIA_CheckBoxControlTypeId:
        case UIA_RadioButtonControlTypeId:
        case UIA_ComboBoxControlTypeId:
        case UIA_HyperlinkControlTypeId:
            return true;
        default:
            return false;
    }
}

const char* control_kind(CONTROLTYPEID id) {
    switch (id) {
        case UIA_ButtonControlTypeId: return "button";
        case UIA_SplitButtonControlTypeId: return "button";
        case UIA_MenuItemControlTypeId: return "menu_item";
        case UIA_TabItemControlTypeId: return "tab";
        case UIA_ListItemControlTypeId: return "list_item";
        case UIA_TreeItemControlTypeId: return "tree_item";
        case UIA_DataItemControlTypeId: return "cell";
        case UIA_EditControlTypeId: return "edit";
        case UIA_CheckBoxControlTypeId: return "checkbox";
        case UIA_RadioButtonControlTypeId: return "radio";
        case UIA_ComboBoxControlTypeId: return "combo";
        case UIA_HyperlinkControlTypeId: return "link";
        case UIA_TextControlTypeId: return "text";
        default: return "control";
    }
}

std::string bstr_to_utf8_clean(BSTR raw) {
    if (!raw) return {};
    const UINT wlen = SysStringLen(raw);
    if (wlen == 0) return {};
    const int needed = WideCharToMultiByte(CP_UTF8, 0, raw, static_cast<int>(wlen), nullptr, 0, nullptr, nullptr);
    if (needed <= 0) return {};
    std::string out(static_cast<size_t>(needed), '\0');
    WideCharToMultiByte(CP_UTF8, 0, raw, static_cast<int>(wlen), out.data(), needed, nullptr, nullptr);
    // Strip tabs/newlines, collapse whitespace, and truncate strictly on UTF-8 character boundaries.
    std::string clean;
    clean.reserve(std::min<size_t>(out.size(), 96));
    bool prev_space = true;
    size_t i = 0;
    while (i < out.size()) {
        const unsigned char ch = static_cast<unsigned char>(out[i]);
        if (ch == '\t' || ch == '\r' || ch == '\n' || ch < 0x20 || ch == ' ') {
            if (!prev_space) {
                if (clean.size() + 1 > 96) break;
                clean.push_back(' ');
                prev_space = true;
            }
            ++i;
            continue;
        }
        size_t clen = 1;
        if ((ch & 0xE0) == 0xC0) clen = 2;
        else if ((ch & 0xF0) == 0xE0) clen = 3;
        else if ((ch & 0xF8) == 0xF0) clen = 4;
        if (i + clen > out.size()) break;
        if (clean.size() + clen > 96) break;
        clean.append(out, i, clen);
        prev_space = false;
        i += clen;
    }
    while (!clean.empty() && clean.back() == ' ') clean.pop_back();
    return clean;
}

bool rect_is_compact(const RECT& rc, LONG crop_w, LONG crop_h) {
    const LONG rw = rc.right - rc.left;
    const LONG rh = rc.bottom - rc.top;
    if (rw <= 0 || rh <= 0) return false;
    const LONG max_w = std::max<LONG>(crop_w * 2, 480);
    const LONG max_h = std::max<LONG>(crop_h * 2, 260);
    return rw <= max_w && rh <= max_h;
}

bool rect_intersects(const RECT& a, LONG left, LONG top, LONG right, LONG bottom) {
    return a.right > left && a.left < right && a.bottom > top && a.top < bottom;
}

bool extract_element(
    IUIAutomationElement* elem,
    IUIAutomationTreeWalker* walker,
    LONG left, LONG top, LONG right, LONG bottom,
    DWORD ignore_pid,
    FoundElement& out
) {
    const LONG crop_w = right - left;
    const LONG crop_h = bottom - top;
    ComPtr<IUIAutomationElement> cur = elem;
    for (int depth = 0; depth < 2 && cur; ++depth) {
        int pid = 0;
        if (SUCCEEDED(cur->get_CurrentProcessId(&pid)) && ignore_pid != 0 && static_cast<DWORD>(pid) == ignore_pid) {
            return false;
        }
        RECT rc{};
        if (FAILED(cur->get_CurrentBoundingRectangle(&rc)) || !rect_is_compact(rc, crop_w, crop_h) ||
            !rect_intersects(rc, left, top, right, bottom)) {
            return false;
        }
        BSTR bname = nullptr;
        std::string name;
        if (SUCCEEDED(cur->get_CurrentName(&bname)) && bname) {
            name = bstr_to_utf8_clean(bname);
            SysFreeString(bname);
        }
        if (!name.empty()) {
            CONTROLTYPEID ctype = 0;
            cur->get_CurrentControlType(&ctype);
            out.left = rc.left;
            out.top = rc.top;
            out.right = rc.right;
            out.bottom = rc.bottom;
            out.kind = control_kind(ctype);
            out.name = std::move(name);
            return true;
        }
        if (!walker) break;
        ComPtr<IUIAutomationElement> parent;
        if (FAILED(walker->GetParentElement(cur.Get(), parent.GetAddressOf())) || !parent) break;
        cur = parent;
    }
    return false;
}

}  // namespace

// Sample UIA elements inside [left, top, right, bottom) in physical virtual-screen pixels.
// Writes UTF-8 TSV lines: "left\ttop\tright\tbottom\tkind\tname\n" into `out` (NUL-terminated).
// Returns bytes written (excluding NUL), or 0 if unavailable / no compact named controls found.
extern "C" __declspec(dllexport) int uia_in_rect(
    LONG left, LONG top, LONG right, LONG bottom,
    DWORD ignore_pid,
    char* out, int cap
) {
    if (!out || cap <= 1 || right <= left || bottom <= top) return 0;
    out[0] = '\0';

    const HRESULT hr_com = CoInitializeEx(nullptr, COINIT_MULTITHREADED);
    const bool need_uninit = SUCCEEDED(hr_com);
    if (FAILED(hr_com) && hr_com != RPC_E_CHANGED_MODE) {
        return 0;
    }

    int written = 0;
    {
        ComPtr<IUIAutomation> uia;
        // Prefer CUIAutomation8 (implements IUIAutomation2 for ConnectionTimeout/TransactionTimeout);
        // fall back to CUIAutomation only if unavailable.
        HRESULT hr_uia = CoCreateInstance(
            __uuidof(CUIAutomation8), nullptr, CLSCTX_INPROC_SERVER,
            __uuidof(IUIAutomation), reinterpret_cast<void**>(uia.GetAddressOf())
        );
        if (FAILED(hr_uia) || !uia) {
            hr_uia = CoCreateInstance(
                __uuidof(CUIAutomation), nullptr, CLSCTX_INPROC_SERVER,
                __uuidof(IUIAutomation), reinterpret_cast<void**>(uia.GetAddressOf())
            );
        }
        if (SUCCEEDED(hr_uia) && uia) {
            // Bound synchronous COM connection and transaction timeouts so unresponsive apps never stall UIA.
            ComPtr<IUIAutomation2> uia2;
            if (SUCCEEDED(uia.As(&uia2)) && uia2) {
                uia2->put_ConnectionTimeout(80);
                uia2->put_TransactionTimeout(80);
            }
            ComPtr<IUIAutomationTreeWalker> walker;
            uia->get_ControlViewWalker(walker.GetAddressOf());

            const LONG w = right - left;
            const LONG h = bottom - top;
            const int cols = std::clamp(static_cast<int>(w / 18), 4, 14);
            const int rows = std::clamp(static_cast<int>(h / 18), 3, 8);
            const ULONGLONG deadline = GetTickCount64() + 120ULL;

            std::vector<FoundElement> found;
            found.reserve(24);

            for (int r = 0; r < rows && found.size() < 24; ++r) {
                if (GetTickCount64() >= deadline) break;
                const LONG sy = top + static_cast<LONG>((static_cast<long long>(r) * 2 + 1) * h / (rows * 2));
                for (int c = 0; c < cols && found.size() < 24; ++c) {
                    if (GetTickCount64() >= deadline) break;
                    const LONG sx = left + static_cast<LONG>((static_cast<long long>(c) * 2 + 1) * w / (cols * 2));
                    POINT pt{sx, sy};
                    ComPtr<IUIAutomationElement> elem;
                    if (FAILED(uia->ElementFromPoint(pt, elem.GetAddressOf())) || !elem) continue;
                    FoundElement item{};
                    if (!extract_element(elem.Get(), walker.Get(), left, top, right, bottom, ignore_pid, item)) continue;
                    const bool dup = std::any_of(found.begin(), found.end(), [&](const FoundElement& e) {
                        return e.name == item.name &&
                               std::abs(e.left - item.left) <= 2 &&
                               std::abs(e.top - item.top) <= 2 &&
                               std::abs(e.right - item.right) <= 2 &&
                               std::abs(e.bottom - item.bottom) <= 2;
                    });
                    if (!dup) found.push_back(std::move(item));
                }
            }

            // Strict weak ordering by row band (center_y / 16), then center_x, then tie-breakers.
            std::sort(found.begin(), found.end(), [](const FoundElement& a, const FoundElement& b) {
                const LONG ay2 = a.top + a.bottom;
                const LONG by2 = b.top + b.bottom;
                const LONG arow = ay2 >= 0 ? (ay2 / 32) : ((ay2 - 31) / 32);
                const LONG brow = by2 >= 0 ? (by2 / 32) : ((by2 - 31) / 32);
                if (arow != brow) return arow < brow;
                const LONG ax2 = a.left + a.right;
                const LONG bx2 = b.left + b.right;
                if (ax2 != bx2) return ax2 < bx2;
                if (ay2 != by2) return ay2 < by2;
                if (a.left != b.left) return a.left < b.left;
                return a.name < b.name;
            });

            std::string buf;
            buf.reserve(static_cast<size_t>(std::min(cap, 4096)));
            for (const auto& e : found) {
                std::string line =
                    std::to_string(e.left) + "\t" +
                    std::to_string(e.top) + "\t" +
                    std::to_string(e.right) + "\t" +
                    std::to_string(e.bottom) + "\t" +
                    e.kind + "\t" + e.name + "\n";
                if (static_cast<int>(buf.size() + line.size()) >= cap) break;
                buf += line;
            }
            if (!buf.empty()) {
                std::memcpy(out, buf.data(), buf.size());
                out[buf.size()] = '\0';
                written = static_cast<int>(buf.size());
            }
        }
    }

    if (need_uninit) CoUninitialize();
    return written;
}

namespace {

void append_unique_element(std::vector<FoundElement>& found, FoundElement&& item) {
    const bool dup = std::any_of(found.begin(), found.end(), [&](const FoundElement& e) {
        return e.name == item.name &&
               std::abs(e.left - item.left) <= 3 &&
               std::abs(e.top - item.top) <= 3 &&
               std::abs(e.right - item.right) <= 3 &&
               std::abs(e.bottom - item.bottom) <= 3;
    });
    if (!dup) found.push_back(std::move(item));
}

bool build_interactive_condition(
    IUIAutomation* uia,
    IUIAutomationCondition* ctrl_cond,
    ComPtr<IUIAutomationCondition>& out_cond
) {
    static const CONTROLTYPEID kInteractiveTypes[] = {
        UIA_ButtonControlTypeId,
        UIA_SplitButtonControlTypeId,
        UIA_MenuItemControlTypeId,
        UIA_TabItemControlTypeId,
        UIA_ListItemControlTypeId,
        UIA_TreeItemControlTypeId,
        UIA_EditControlTypeId,
        UIA_CheckBoxControlTypeId,
        UIA_RadioButtonControlTypeId,
        UIA_ComboBoxControlTypeId,
        UIA_HyperlinkControlTypeId,
    };
    std::vector<ComPtr<IUIAutomationCondition>> holders;
    std::vector<IUIAutomationCondition*> raw;
    holders.reserve(sizeof(kInteractiveTypes) / sizeof(kInteractiveTypes[0]));
    raw.reserve(sizeof(kInteractiveTypes) / sizeof(kInteractiveTypes[0]));
    for (CONTROLTYPEID ctype : kInteractiveTypes) {
        VARIANT v{};
        v.vt = VT_I4;
        v.lVal = static_cast<LONG>(ctype);
        ComPtr<IUIAutomationCondition> c;
        if (SUCCEEDED(uia->CreatePropertyCondition(UIA_ControlTypePropertyId, v, c.GetAddressOf())) && c) {
            raw.push_back(c.Get());
            holders.push_back(std::move(c));
        }
    }
    if (raw.empty()) return false;
    ComPtr<IUIAutomationCondition> or_cond;
    if (FAILED(uia->CreateOrConditionFromNativeArray(raw.data(), static_cast<int>(raw.size()), or_cond.GetAddressOf())) || !or_cond) {
        return false;
    }
    if (ctrl_cond) {
        if (SUCCEEDED(uia->CreateAndCondition(ctrl_cond, or_cond.Get(), out_cond.GetAddressOf())) && out_cond) {
            return true;
        }
    }
    out_cond = std::move(or_cond);
    return true;
}

struct ComScope {
    bool need_uninit;
    ~ComScope() {
        if (need_uninit) CoUninitialize();
    }
};

bool is_owned_xaml_island_root(HWND hit_root, HWND expected_root) {
    if (!hit_root || !expected_root) return false;
    if (GetWindow(hit_root, GW_OWNER) != expected_root) return false;
    wchar_t cls[96]{};
    const int n = GetClassNameW(hit_root, cls, static_cast<int>(sizeof(cls) / sizeof(cls[0])));
    if (n <= 0) return false;
    return std::wcscmp(cls, L"Windows.UI.Core.CoreWindow") == 0 ||
           std::wcscmp(cls, L"XamlExplorerHostIslandWindow") == 0;
}

LONG round_half_even(double v) {
    const double fl = std::floor(v);
    const double diff = v - fl;
    const long long iv = static_cast<long long>(fl);
    if (diff > 0.5) return static_cast<LONG>(iv + 1);
    if (diff < 0.5) return static_cast<LONG>(iv);
    return static_cast<LONG>((iv & 1LL) ? (iv + 1) : iv);
}

bool is_taskbar_hwnd(HWND h) {
    wchar_t cls[64]{};
    if (!h || GetClassNameW(h, cls, 64) <= 0) return false;
    return std::wcscmp(cls, L"Shell_TrayWnd") == 0 ||
           std::wcscmp(cls, L"Shell_SecondaryTrayWnd") == 0;
}

bool is_tray_control(
    const std::string& cls_name,
    const std::string& auto_id,
    const RECT& rc,
    bool has_notify_rc,
    const RECT& notify_rc
) {
    if (cls_name.find("SystemTray") != std::string::npos) return true;
    if (auto_id.find("NotifyItem") != std::string::npos ||
        auto_id.find("SystemTray") != std::string::npos ||
        auto_id.find("NotificationChevron") != std::string::npos) {
        return true;
    }
    if (has_notify_rc) {
        const LONG cx = rc.left + (rc.right - rc.left) / 2;
        const LONG cy = rc.top + (rc.bottom - rc.top) / 2;
        if (cx >= notify_rc.left && cx < notify_rc.right &&
            cy >= notify_rc.top && cy < notify_rc.bottom) {
            return true;
        }
    }
    return false;
}

bool collect_subtree_interactive(
    IUIAutomation* uia,
    HWND root_hwnd,
    IUIAutomationElement* root,
    IUIAutomationCondition* interactive_cond,
    IUIAutomationCacheRequest* cache_req,
    LONG mon_l, LONG mon_t, LONG mon_r, LONG mon_b,
    DWORD ignore_pid,
    int units_x, int units_y,
    bool is_taskbar,
    ULONGLONG start_deadline,
    size_t max_found,
    int max_scan,
    std::vector<FoundElement>& found
) {
    if (!uia || !root || !root_hwnd || !interactive_cond || found.size() >= max_found) return true;
    if (GetTickCount64() >= start_deadline) return false;

    HWND expected_root = GetAncestor(root_hwnd, GA_ROOT);
    if (!expected_root) expected_root = root_hwnd;
    DWORD expected_pid = 0;
    GetWindowThreadProcessId(root_hwnd, &expected_pid);
    bool has_notify_rc = false;
    RECT notify_rc{};
    if (is_taskbar) {
        HWND notify = FindWindowExW(root_hwnd, nullptr, L"TrayNotifyWnd", nullptr);
        if (notify && IsWindowVisible(notify) && GetWindowRect(notify, &notify_rc) &&
            notify_rc.right > notify_rc.left && notify_rc.bottom > notify_rc.top) {
            has_notify_rc = true;
        }
    }
    const LONG ux = static_cast<LONG>(std::max(1, units_x));
    const LONG uy = static_cast<LONG>(std::max(1, units_y));
    const double denom_x = static_cast<double>(std::max<LONG>(1, (mon_r - mon_l) - 1));
    const double denom_y = static_cast<double>(std::max<LONG>(1, (mon_b - mon_t) - 1));

    // Single cross-process TreeScope_Subtree FindAllBuildCache reaches deep UI trees
    // (Windows 11 Start/Search XAML, Electron, Chromium, Office) in one IPC call.
    ComPtr<IUIAutomationElementArray> matches;
    const HRESULT hr_find = root->FindAllBuildCache(TreeScope_Subtree, interactive_cond, cache_req, matches.GetAddressOf());
    if (FAILED(hr_find)) {
        return false;
    }
    if (!matches) return true;
    int len = 0;
    if (FAILED(matches->get_Length(&len))) {
        return false;
    }
    if (len <= 0) return true;

    // Grant a bounded post-IPC scan budget (25 ms) so an already-fetched array from a
    // slower Electron/Office query is not discarded immediately when FindAllBuildCache finishes.
    const ULONGLONG scan_deadline = GetTickCount64() + 25ULL;
    const int limit = std::min(len, max_scan);
    bool truncated = false;
    bool had_transient_err = false;
    for (int i = 0; i < limit && found.size() < max_found; ++i) {
        if (GetTickCount64() >= scan_deadline) {
            truncated = true;
            break;
        }
        ComPtr<IUIAutomationElement> child;
        if (FAILED(matches->GetElement(i, child.GetAddressOf())) || !child) continue;

        int pid = 0;
        if (SUCCEEDED(child->get_CachedProcessId(&pid)) && ignore_pid != 0 && static_cast<DWORD>(pid) == ignore_pid) {
            continue;
        }
        BOOL offscreen = FALSE;
        if (SUCCEEDED(child->get_CachedIsOffscreen(&offscreen)) && offscreen) {
            continue;
        }
        // Fail-closed on password check: if property query fails, skip the control.
        BOOL is_pwd = TRUE;
        if (FAILED(child->get_CachedIsPassword(&is_pwd)) || is_pwd) {
            continue;
        }
        BOOL enabled = FALSE;
        if (FAILED(child->get_CachedIsEnabled(&enabled)) || !enabled) {
            continue;
        }
        RECT rc{};
        if (FAILED(child->get_CachedBoundingRectangle(&rc)) || rc.right <= rc.left || rc.bottom <= rc.top) {
            continue;
        }
        if (!rect_intersects(rc, mon_l, mon_t, mon_r, mon_b)) {
            continue;
        }
        CONTROLTYPEID ctype = 0;
        if (FAILED(child->get_CachedControlType(&ctype)) || !is_interactive_control(ctype)) {
            continue;
        }
        const LONG rw = rc.right - rc.left;
        const LONG rh = rc.bottom - rc.top;
        // Exclude tiny/degenerate widgets and giant container surfaces.
        if (rw < 6 || rh < 6 || (rw > 900 && rh > 420)) {
            continue;
        }

        // Compute the exact quantized physical click pixel after wire (0..999) -> model units (ux,uy)
        // -> Actions.point() round-trip, and run occlusion hit-testing at that exact click pixel.
        const double cx_rel = ((static_cast<double>(rc.left) + static_cast<double>(rc.right)) / 2.0) - static_cast<double>(mon_l);
        const double cy_rel = ((static_cast<double>(rc.top) + static_cast<double>(rc.bottom)) / 2.0) - static_cast<double>(mon_t);
        if (cx_rel < 0.0 || cx_rel >= static_cast<double>(mon_r - mon_l) ||
            cy_rel < 0.0 || cy_rel >= static_cast<double>(mon_b - mon_t)) {
            continue;
        }
        const LONG nx = std::max<LONG>(0, std::min<LONG>(999, round_half_even(cx_rel * 999.0 / denom_x)));
        const LONG ny = std::max<LONG>(0, std::min<LONG>(999, round_half_even(cy_rel * 999.0 / denom_y)));
        const LONG mx = std::max<LONG>(0, std::min<LONG>(ux, round_half_even(static_cast<double>(nx) * static_cast<double>(ux) / 999.0)));
        const LONG my = std::max<LONG>(0, std::min<LONG>(uy, round_half_even(static_cast<double>(ny) * static_cast<double>(uy) / 999.0)));
        const LONG rx = mon_l + round_half_even((static_cast<double>(mx) / static_cast<double>(ux)) * denom_x);
        const LONG ry = mon_t + round_half_even((static_cast<double>(my) / static_cast<double>(uy)) * denom_y);
        if (rx < rc.left || rx >= rc.right || ry < rc.top || ry >= rc.bottom) {
            continue;
        }

        // Strict occlusion hit-test at the quantized click pixel: default requires GA_ROOT == expected_root.
        // Only an owned XAML/CoreWindow island root whose ElementFromPoint(click_pt) resolves to
        // this exact control is exempted; transient HRESULT failures signal partial retry.
        POINT click_pt{rx, ry};
        HWND hit = WindowFromPoint(click_pt);
        HWND hit_root = hit ? GetAncestor(hit, GA_ROOT) : nullptr;
        if (!hit_root) hit_root = hit;
        bool visible_hit = (hit != nullptr) && (hit_root == expected_root);
        if (!visible_hit && !is_taskbar && hit_root && expected_pid != 0) {
            DWORD hit_pid = 0;
            GetWindowThreadProcessId(hit_root, &hit_pid);
            if (hit_pid == expected_pid && is_owned_xaml_island_root(hit_root, expected_root)) {
                ComPtr<IUIAutomationElement> pt_elem;
                BOOL same = FALSE;
                const HRESULT hr_pt = uia->ElementFromPoint(click_pt, pt_elem.GetAddressOf());
                if (FAILED(hr_pt)) {
                    had_transient_err = true;
                } else if (pt_elem) {
                    const HRESULT hr_cmp = uia->CompareElements(pt_elem.Get(), child.Get(), &same);
                    if (FAILED(hr_cmp)) {
                        had_transient_err = true;
                    } else if (same) {
                        visible_hit = true;
                    }
                }
            }
        }
        if (!visible_hit) {
            continue;
        }

        BSTR bname = nullptr;
        std::string name;
        if (SUCCEEDED(child->get_CachedName(&bname)) && bname) {
            name = bstr_to_utf8_clean(bname);
            SysFreeString(bname);
        }
        if (name.empty()) continue;

        const char* area = "window";
        if (is_taskbar) {
            std::string cls_name;
            BSTR bcls = nullptr;
            if (SUCCEEDED(child->get_CachedClassName(&bcls)) && bcls) {
                cls_name = bstr_to_utf8_clean(bcls);
                SysFreeString(bcls);
            }
            std::string auto_id;
            BSTR baid = nullptr;
            if (SUCCEEDED(child->get_CachedAutomationId(&baid)) && baid) {
                auto_id = bstr_to_utf8_clean(baid);
                SysFreeString(baid);
            }
            area = is_tray_control(cls_name, auto_id, rc, has_notify_rc, notify_rc) ? "tray" : "taskbar";
        }

        FoundElement item{rc.left, rc.top, rc.right, rc.bottom, control_kind(ctype), std::move(name), area};
        append_unique_element(found, std::move(item));
    }
    return !truncated && !had_transient_err;
}

}  // namespace

// Collect interactive UIA controls from the foreground window (if intersecting the active monitor)
// and from the monitor's taskbar via single-IPC TreeScope_Subtree FindAllBuildCache queries
// (60 ms COM timeouts, 25 ms post-IPC scan cap per root; callers invoke this off the capture thread).
// Return value encoding:
//   >= 0 : complete result, bytes written to out.
//   -1   : transient COM/UIA failure with 0 bytes written (caller keeps dirty and retries).
//   < -1 : partial result with ((-ret) - 1) bytes written to out, plus transient error/truncation
//          (caller may use returned taskbar/partial controls while scheduling a background retry).
// Writes UTF-8 TSV lines: "left\ttop\tright\tbottom\tkind\tarea\tname\n".
extern "C" __declspec(dllexport) int uia_active_elements(
    HWND fg_hwnd,
    LONG mon_l, LONG mon_t, LONG mon_r, LONG mon_b,
    DWORD ignore_pid,
    int units_x, int units_y,
    char* out, int cap
) {
    if (!out || cap <= 1 || mon_r <= mon_l || mon_b <= mon_t) return 0;
    out[0] = '\0';

    try {
        const HRESULT hr_com = CoInitializeEx(nullptr, COINIT_MULTITHREADED);
        if (FAILED(hr_com) && hr_com != RPC_E_CHANGED_MODE) {
            return -1;
        }
        ComScope com_guard{SUCCEEDED(hr_com)};

        int written = 0;
        bool had_error = false;
        {
            ComPtr<IUIAutomation> uia;
            HRESULT hr_uia = CoCreateInstance(
                __uuidof(CUIAutomation8), nullptr, CLSCTX_INPROC_SERVER,
                __uuidof(IUIAutomation), reinterpret_cast<void**>(uia.GetAddressOf())
            );
            if (FAILED(hr_uia) || !uia) {
                hr_uia = CoCreateInstance(
                    __uuidof(CUIAutomation), nullptr, CLSCTX_INPROC_SERVER,
                    __uuidof(IUIAutomation), reinterpret_cast<void**>(uia.GetAddressOf())
                );
            }
            if (FAILED(hr_uia) || !uia) {
                had_error = true;
            } else {
                ComPtr<IUIAutomation2> uia2;
                if (SUCCEEDED(uia.As(&uia2)) && uia2) {
                    uia2->put_ConnectionTimeout(60);
                    uia2->put_TransactionTimeout(60);
                }
                ComPtr<IUIAutomationCondition> ctrl_cond;
                ComPtr<IUIAutomationCondition> interactive_cond;
                ComPtr<IUIAutomationCacheRequest> cache_req;
                if (SUCCEEDED(uia->get_ControlViewCondition(ctrl_cond.GetAddressOf())) && ctrl_cond &&
                    build_interactive_condition(uia.Get(), ctrl_cond.Get(), interactive_cond) &&
                    SUCCEEDED(uia->CreateCacheRequest(cache_req.GetAddressOf())) && cache_req) {
                    cache_req->AddProperty(UIA_NamePropertyId);
                    cache_req->AddProperty(UIA_ControlTypePropertyId);
                    cache_req->AddProperty(UIA_BoundingRectanglePropertyId);
                    cache_req->AddProperty(UIA_ProcessIdPropertyId);
                    cache_req->AddProperty(UIA_IsOffscreenPropertyId);
                    cache_req->AddProperty(UIA_IsEnabledPropertyId);
                    cache_req->AddProperty(UIA_IsPasswordPropertyId);
                    cache_req->AddProperty(UIA_ClassNamePropertyId);
                    cache_req->AddProperty(UIA_AutomationIdPropertyId);

                    const ULONGLONG fg_deadline = GetTickCount64() + 70ULL;
                    std::vector<FoundElement> found;
                    found.reserve(40);

                    // 1. Active foreground window (strictly when it intersects the captured monitor;
                    // skip taskbar roots here so step 2 classifies tray/taskbar accurately without duplicate IPC)
                    if (fg_hwnd && !is_taskbar_hwnd(fg_hwnd) && IsWindowVisible(fg_hwnd) && !IsIconic(fg_hwnd)) {
                        DWORD fg_pid = 0;
                        GetWindowThreadProcessId(fg_hwnd, &fg_pid);
                        RECT fg_rc{};
                        if ((ignore_pid == 0 || fg_pid != ignore_pid) &&
                            GetWindowRect(fg_hwnd, &fg_rc) &&
                            rect_intersects(fg_rc, mon_l, mon_t, mon_r, mon_b)) {
                            ComPtr<IUIAutomationElement> fg_root;
                            if (SUCCEEDED(uia->ElementFromHandle(fg_hwnd, fg_root.GetAddressOf())) && fg_root) {
                                if (!collect_subtree_interactive(
                                        uia.Get(), fg_hwnd, fg_root.Get(), interactive_cond.Get(), cache_req.Get(),
                                        mon_l, mon_t, mon_r, mon_b, ignore_pid, units_x, units_y,
                                        /*is_taskbar=*/false, fg_deadline, 28, 400, found)) {
                                    had_error = true;
                                }
                            } else {
                                had_error = true;
                            }
                        }
                    }

                    // 2. Taskbar on this monitor (dedicated 30 ms budget so slow apps do not starve taskbar icons)
                    const ULONGLONG tray_deadline = GetTickCount64() + 30ULL;
                    const wchar_t* tray_classes[2] = {L"Shell_TrayWnd", L"Shell_SecondaryTrayWnd"};
                    for (int tc = 0; tc < 2 && found.size() < 40 && GetTickCount64() < tray_deadline; ++tc) {
                        HWND tray = nullptr;
                        while ((tray = FindWindowExW(nullptr, tray, tray_classes[tc], nullptr)) != nullptr &&
                               found.size() < 40 && GetTickCount64() < tray_deadline) {
                            if (!IsWindowVisible(tray)) continue;
                            RECT trc{};
                            if (!GetWindowRect(tray, &trc) || !rect_intersects(trc, mon_l, mon_t, mon_r, mon_b)) {
                                continue;
                            }
                            ComPtr<IUIAutomationElement> tray_root;
                            if (SUCCEEDED(uia->ElementFromHandle(tray, tray_root.GetAddressOf())) && tray_root) {
                                if (!collect_subtree_interactive(
                                        uia.Get(), tray, tray_root.Get(), interactive_cond.Get(), cache_req.Get(),
                                        mon_l, mon_t, mon_r, mon_b, ignore_pid, units_x, units_y,
                                        /*is_taskbar=*/true, tray_deadline, 40, 200, found)) {
                                    had_error = true;
                                }
                            } else {
                                had_error = true;
                            }
                        }
                    }

                    std::sort(found.begin(), found.end(), [](const FoundElement& a, const FoundElement& b) {
                        const LONG ay2 = a.top + a.bottom;
                        const LONG by2 = b.top + b.bottom;
                        const LONG arow = ay2 >= 0 ? (ay2 / 32) : ((ay2 - 31) / 32);
                        const LONG brow = by2 >= 0 ? (by2 / 32) : ((by2 - 31) / 32);
                        if (arow != brow) return arow < brow;
                        const LONG ax2 = a.left + a.right;
                        const LONG bx2 = b.left + b.right;
                        if (ax2 != bx2) return ax2 < bx2;
                        if (ay2 != by2) return ay2 < by2;
                        if (a.left != b.left) return a.left < b.left;
                        return a.name < b.name;
                    });

                    std::string buf;
                    buf.reserve(static_cast<size_t>(std::min(cap, 6144)));
                    for (const auto& e : found) {
                        std::string line =
                            std::to_string(e.left) + "\t" +
                            std::to_string(e.top) + "\t" +
                            std::to_string(e.right) + "\t" +
                            std::to_string(e.bottom) + "\t" +
                            e.kind + "\t" + (e.area ? e.area : "window") + "\t" + e.name + "\n";
                        if (static_cast<int>(buf.size() + line.size()) >= cap) break;
                        buf += line;
                    }
                    if (!buf.empty()) {
                        std::memcpy(out, buf.data(), buf.size());
                        out[buf.size()] = '\0';
                        written = static_cast<int>(buf.size());
                    }
                } else {
                    had_error = true;
                }
            }
        }

        if (had_error) return -(written + 1);
        return written;
    } catch (...) {
        out[0] = '\0';
        return -1;
    }
}
