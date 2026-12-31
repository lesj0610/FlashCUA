// Only change the image that goes to Live. Screen sharing, ordinary screen
// captures and the physical monitor all show the same controls to the user.
//
// Desktop Duplication cannot exclude a particular window. Ask the Windows
// magnifier for the unobstructed pixels in the part covered by Live's UI.
// Replace that rectangle in the capture texture before the normal shader runs.
// A single capture thread owns the control and its synchronous callback.
#pragma once
#include <magnification.h>
#include <algorithm>
#include <cstring>
#include <iterator>
#include <vector>

namespace {
constexpr HRESULT E_FILTER_NO_CALLBACK = static_cast<HRESULT>(0x80040F01L);
constexpr HRESULT E_FILTER_FORMAT = static_cast<HRESULT>(0x80040F02L);
constexpr HRESULT E_FILTER_API_FAIL = static_cast<HRESULT>(0x80040F03L);

struct WindowFilter {
    HWND panel = nullptr, host = nullptr, magnifier = nullptr;
    DWORD thread = 0;
    RECT monitor{}, patch{};
    RECT prevRects[32]{}, curRects[32]{};
    int prevCount = 0, curCount = 0;
    HWND windows[32]{};
    int count = 0;
    int hostW = 0, hostH = 0;
    bool initialized = false, overflow = false;
    HRESULT result = E_FILTER_NO_CALLBACK;
    ID3D11DeviceContext* context = nullptr;
    ID3D11Texture2D* texture = nullptr;
    HDC gdi = nullptr;
    int outWidth = 0, outHeight = 0;

    ~WindowFilter() {
        destroyControls();
        if (initialized) MagUninitialize();
    }

    static HRESULT error() {
        const DWORD code = GetLastError();
        return code ? HRESULT_FROM_WIN32(code) : E_FILTER_API_FAIL;
    }

    static WindowFilter*& receiving() {
        static thread_local WindowFilter* filter = nullptr;
        return filter;
    }

    void destroyControls() {
        if (host) {
            DestroyWindow(host);
            host = nullptr;
            magnifier = nullptr;
        }
        hostW = hostH = 0;
    }

    HRESULT createControls() {
        destroyControls();
        // Hidden host. No change to the user's magnification, focus or desktop.
        host = CreateWindowExW(WS_EX_NOACTIVATE | WS_EX_LAYERED | WS_EX_TOOLWINDOW | WS_EX_TRANSPARENT,
            L"Static", L"", WS_POPUP, monitor.left, monitor.top, 1, 1, nullptr, nullptr, nullptr, nullptr);
        if (!host) return error();
        magnifier = CreateWindowExW(0, WC_MAGNIFIERW, L"", WS_CHILD | WS_VISIBLE,
            0, 0, 1, 1, host, nullptr, nullptr, nullptr);
        if (!magnifier || !MagSetImageScalingCallback(magnifier, pixels)) {
            HRESULT hr = error();
            destroyControls();
            return hr;
        }
        hostW = hostH = 1;
        return S_OK;
    }

    HRESULT init(HWND bar, RECT area) {
        panel = bar;
        thread = GetWindowThreadProcessId(panel, nullptr);
        if (!thread || IsRectEmpty(&area)) return E_INVALIDARG;
        monitor = area;
        initialized = MagInitialize() != FALSE;
        if (!initialized) return error();
        return createControls();
    }

    static BOOL CALLBACK collect(HWND window, LPARAM data) {
        auto& f = *reinterpret_cast<WindowFilter*>(data);
        RECT bounds, overlap;
        if (!IsWindowVisible(window) || IsIconic(window) || !GetWindowRect(window, &bounds) ||
            !IntersectRect(&overlap, &bounds, &f.monitor)) return TRUE;
        if (f.count >= static_cast<int>(std::size(f.windows)) ||
            f.curCount >= static_cast<int>(std::size(f.curRects))) {
            f.overflow = true;
            return FALSE;
        }
        f.windows[f.count++] = window;
        f.curRects[f.curCount++] = overlap;
        return TRUE;
    }

    static bool rectsCloseOrOverlap(const RECT& a, const RECT& b) {
        constexpr LONG pad = 16;
        return a.left <= b.right + pad && a.right + pad >= b.left &&
               a.top <= b.bottom + pad && a.bottom + pad >= b.top;
    }

    HRESULT patchOne(const RECT& r) {
        if (!host || !magnifier) {
            TRY(createControls());
            windows[0] = host;
        }
        const int w = r.right - r.left, h = r.bottom - r.top;
        if (w <= 0 || h <= 0) return S_OK;
        if (w != hostW || h != hostH) {
            const UINT flags = SWP_NOMOVE | SWP_NOACTIVATE | SWP_NOZORDER;
            if (!SetWindowPos(host, nullptr, 0, 0, w, h, flags) ||
                !SetWindowPos(magnifier, nullptr, 0, 0, w, h, flags)) {
                hostW = hostH = 0;
                return error();
            }
            hostW = w;
            hostH = h;
        }
        if (!MagSetWindowFilterList(magnifier, MW_FILTERMODE_EXCLUDE, count, windows))
            return error();
        patch = r;
        result = E_FILTER_NO_CALLBACK;
        SetLastError(0);
        receiving() = this;
        BOOL ok = MagSetWindowSource(magnifier, patch);
        receiving() = nullptr;
        if (!ok) return (result != E_FILTER_NO_CALLBACK) ? result : error();
        return result;
    }

    HRESULT refreshOnce() {
        if (GetWindowThreadProcessId(panel, nullptr) != thread) return E_HANDLE;
        if (!host || !magnifier) {
            TRY(createControls());
        }
        // Reserve the first entry for the magnifier host. The other entries
        // are the visible bar, annotations and popups on its own UI thread.
        count = 1;
        windows[0] = host;
        curCount = 0;
        overflow = false;
        EnumThreadWindows(thread, collect, reinterpret_cast<LPARAM>(this));
        if (overflow) return E_BOUNDS;

        // Combine current and previous rects so moved/resized/hidden windows
        // clear stale presentation pixels, while keeping distant windows
        // (e.g. top bar + bottom click mark) as separate small patches instead
        // of one giant monitor-tall UnionRect.
        RECT rects[64]{};
        int n = 0;
        for (int i = 0; i < curCount && n < 64; ++i) rects[n++] = curRects[i];
        for (int i = 0; i < prevCount && n < 64; ++i) rects[n++] = prevRects[i];
        bool merged = true;
        while (merged) {
            merged = false;
            for (int i = 0; i < n; ++i) {
                for (int j = i + 1; j < n; ++j) {
                    if (rectsCloseOrOverlap(rects[i], rects[j])) {
                        UnionRect(&rects[i], &rects[i], &rects[j]);
                        rects[j] = rects[--n];
                        merged = true;
                        break;
                    }
                }
                if (merged) break;
            }
        }
        for (int i = 0; i < n; ++i) {
            HRESULT hr = patchOne(rects[i]);
            if (FAILED(hr)) return hr;
        }
        prevCount = curCount;
        for (int i = 0; i < curCount; ++i) prevRects[i] = curRects[i];
        return S_OK;
    }

    HRESULT refresh() {
        HRESULT hr = refreshOnce();
        if (SUCCEEDED(hr) || hr == E_HANDLE || hr == E_BOUNDS) return hr;
        // Transient DWM/Magnifier failures (e.g. resize or overlay hide race)
        // recover cleanly after recreating the hidden magnifier control once.
        if (SUCCEEDED(createControls())) {
            hr = refreshOnce();
        }
        return hr;
    }

    static BOOL CALLBACK pixels(HWND, void* src, MAGIMAGEHEADER info, void*, MAGIMAGEHEADER,
                                RECT, RECT, HRGN) {
        auto* f = receiving();
        if (!f || !src) return FALSE;
        try {
            const int w = f->patch.right - f->patch.left, h = f->patch.bottom - f->patch.top;
            if (w <= 0 || h <= 0) {
                f->result = E_FILTER_FORMAT;
                return FALSE;
            }
            const size_t rowBytes = static_cast<size_t>(4) * static_cast<size_t>(info.width);
            const size_t neededBytes = static_cast<size_t>(info.stride) * static_cast<size_t>(info.height);
            if (info.width != static_cast<UINT>(w) || info.height != static_cast<UINT>(h) ||
                info.stride < rowBytes || info.offset > info.cbSize ||
                (info.cbSize - info.offset) < neededBytes) {
                f->result = E_FILTER_FORMAT;
                return FALSE;
            }
            const auto* data = static_cast<const unsigned char*>(src) + info.offset;
            const int x = f->patch.left - f->monitor.left, y = f->patch.top - f->monitor.top;
            if (f->texture) {
                D3D11_BOX dest{UINT(x), UINT(y), 0, UINT(x + w), UINT(y + h), 1};
                f->context->UpdateSubresource(f->texture, 0, &dest, data, info.stride, 0);
            } else {
                const int W = f->monitor.right - f->monitor.left, H = f->monitor.bottom - f->monitor.top;
                int left = x * f->outWidth / W, top = y * f->outHeight / H;
                int right = ((x + w) * f->outWidth + W - 1) / W;
                int bottom = ((y + h) * f->outHeight + H - 1) / H;
                const void* dibBits = data;
                std::vector<unsigned char> packed;
                if (info.stride != rowBytes) {
                    packed.resize(rowBytes * static_cast<size_t>(h));
                    for (int row = 0; row < h; ++row) {
                        std::memcpy(packed.data() + static_cast<size_t>(row) * rowBytes,
                                    data + static_cast<size_t>(row) * info.stride, rowBytes);
                    }
                    dibBits = packed.data();
                }
                BITMAPINFO bmi{};
                bmi.bmiHeader.biSize = sizeof(BITMAPINFOHEADER);
                bmi.bmiHeader.biWidth = w;
                bmi.bmiHeader.biHeight = -h;
                bmi.bmiHeader.biPlanes = 1;
                bmi.bmiHeader.biBitCount = 32;
                if (StretchDIBits(f->gdi, left, top, right - left, bottom - top, 0, 0, w, h,
                                  dibBits, &bmi, DIB_RGB_COLORS, SRCCOPY) <= 0) {
                    f->result = error();
                    return FALSE;
                }
            }
            f->result = S_OK;
            return TRUE;
        } catch (...) {
            f->result = E_OUTOFMEMORY;
            return FALSE;
        }
    }
};
} // namespace

extern "C" __declspec(dllexport) HRESULT filter_open(HWND panel, int x, int y, int w, int h, WindowFilter** out) {
    if (!out) return E_INVALIDARG;
    *out = nullptr;
    std::unique_ptr<WindowFilter> f(new (std::nothrow) WindowFilter());
    if (!f) return E_OUTOFMEMORY;
    TRY(f->init(panel, {x, y, x + w, y + h}));
    *out = f.release();
    return S_OK;
}

extern "C" __declspec(dllexport) HRESULT filter_gdi(WindowFilter* f, HDC dc, int width, int height) {
    if (!f || !dc) return E_INVALIDARG;
    f->context = nullptr;
    f->texture = nullptr;
    f->gdi = dc;
    f->outWidth = width;
    f->outHeight = height;
    HRESULT hr = f->refresh();
    f->gdi = nullptr;
    return hr;
}

extern "C" __declspec(dllexport) HRESULT filter_gdi_rect(WindowFilter* f, HDC dc, int x, int y, int width, int height) {
    if (!f || !dc || width <= 0 || height <= 0) return E_INVALIDARG;
    const RECT savedMonitor = f->monitor;
    RECT savedPrevRects[32]{};
    const int savedPrevCount = f->prevCount;
    for (int i = 0; i < savedPrevCount; ++i) savedPrevRects[i] = f->prevRects[i];
    RECT savedCurRects[32]{};
    const int savedCurCount = f->curCount;
    for (int i = 0; i < savedCurCount; ++i) savedCurRects[i] = f->curRects[i];
    ID3D11DeviceContext* savedCtx = f->context;
    ID3D11Texture2D* savedTex = f->texture;
    HDC savedGdi = f->gdi;
    const int savedOutW = f->outWidth;
    const int savedOutH = f->outHeight;
    f->monitor = {x, y, x + width, y + height};
    f->prevCount = 0;
    f->curCount = 0;
    f->context = nullptr;
    f->texture = nullptr;
    f->gdi = dc;
    f->outWidth = width;
    f->outHeight = height;
    HRESULT hr = f->refresh();
    f->monitor = savedMonitor;
    f->prevCount = savedPrevCount;
    for (int i = 0; i < savedPrevCount; ++i) f->prevRects[i] = savedPrevRects[i];
    f->curCount = savedCurCount;
    for (int i = 0; i < savedCurCount; ++i) f->curRects[i] = savedCurRects[i];
    f->context = savedCtx;
    f->texture = savedTex;
    f->gdi = savedGdi;
    f->outWidth = savedOutW;
    f->outHeight = savedOutH;
    return hr;
}

extern "C" __declspec(dllexport) void filter_close(WindowFilter* f) {
    delete f;
}
