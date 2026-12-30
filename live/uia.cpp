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
#include <cstring>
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
};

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
    // Strip tabs/newlines and collapse whitespace so TSV output stays single-line and compact.
    std::string clean;
    clean.reserve(std::min<size_t>(out.size(), 96));
    bool prev_space = true;
    for (unsigned char ch : out) {
        if (ch == '\t' || ch == '\r' || ch == '\n' || ch < 0x20) {
            if (!prev_space) {
                clean.push_back(' ');
                prev_space = true;
            }
        } else if (ch == ' ') {
            if (!prev_space) {
                clean.push_back(' ');
                prev_space = true;
            }
        } else {
            clean.push_back(static_cast<char>(ch));
            prev_space = false;
        }
        if (clean.size() >= 96) break;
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
        const HRESULT hr_uia = CoCreateInstance(
            __uuidof(CUIAutomation), nullptr, CLSCTX_INPROC_SERVER,
            __uuidof(IUIAutomation), reinterpret_cast<void**>(uia.GetAddressOf())
        );
        if (SUCCEEDED(hr_uia) && uia) {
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

            std::sort(found.begin(), found.end(), [](const FoundElement& a, const FoundElement& b) {
                const LONG ay = (a.top + a.bottom) / 2;
                const LONG by = (b.top + b.bottom) / 2;
                if (std::abs(ay - by) > 12) return ay < by;
                return (a.left + a.right) < (b.left + b.right);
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
