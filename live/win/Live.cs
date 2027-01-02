// Windows counterpart of live/mac/Sources/Live/App.swift. Only this process
// owns the UI. The parent owns the Live link, input, Esc and local services.
using System;
using System.Collections;
using System.Collections.Generic;
using System.IO;
using System.Media;
using System.Reflection;
using System.Runtime.InteropServices;
using System.Text;
using System.Threading;
using System.Web.Script.Serialization;
using System.Windows;
using System.Windows.Automation;
using System.Windows.Controls;
using System.Windows.Controls.Primitives;
using System.Windows.Input;
using System.Windows.Interop;
using System.Windows.Markup;
using System.Windows.Media;
using System.Windows.Media.Animation;
using System.Windows.Threading;
using Drawing = System.Drawing;
using Drawing2D = System.Drawing.Drawing2D;
using Forms = System.Windows.Forms;
using MediaBrushes = System.Windows.Media.Brushes;
using ShapePath = System.Windows.Shapes.Path;
using WpfPoint = System.Windows.Point;

namespace FlashCUA {
    internal sealed class Live {
        [StructLayout(LayoutKind.Sequential)]
        struct POINT { public int X, Y; }

        [StructLayout(LayoutKind.Sequential)]
        struct RECT { public int Left, Top, Right, Bottom; }

        [StructLayout(LayoutKind.Sequential)]
        struct MONITORINFO {
            public int cbSize;
            public RECT rcMonitor;
            public RECT rcWork;
            public uint dwFlags;
        }

        [StructLayout(LayoutKind.Sequential)]
        struct MSLLHOOKSTRUCT {
            public POINT pt;
            public uint mouseData;
            public uint flags;
            public uint time;
            public IntPtr dwExtraInfo;
        }

        [StructLayout(LayoutKind.Sequential)]
        struct KBDLLHOOKSTRUCT {
            public uint vkCode;
            public uint scanCode;
            public uint flags;
            public uint time;
            public IntPtr dwExtraInfo;
        }

        delegate IntPtr LowLevelProc(int nCode, IntPtr wParam, IntPtr lParam);

        [DllImport("user32.dll")] static extern IntPtr GetForegroundWindow();
        [DllImport("user32.dll")] static extern bool SetForegroundWindow(IntPtr window);
        [DllImport("user32.dll")] static extern bool IsWindow(IntPtr window);
        [DllImport("user32.dll")] static extern bool IsWindowVisible(IntPtr window);
        [DllImport("user32.dll")] static extern bool IsIconic(IntPtr window);
        [DllImport("user32.dll")] static extern IntPtr GetWindow(IntPtr hWnd, uint uCmd);
        [DllImport("user32.dll")] static extern IntPtr GetTopWindow(IntPtr hWnd);
        [DllImport("user32.dll")] static extern IntPtr GetShellWindow();
        [DllImport("user32.dll")] static extern uint GetWindowThreadProcessId(IntPtr hWnd, out uint lpdwProcessId);
        [DllImport("user32.dll")] static extern IntPtr FindWindow(string cls, string name);
        [DllImport("user32.dll")] static extern bool PostMessage(IntPtr hwnd, int msg, IntPtr w, IntPtr l);
        [DllImport("user32.dll", SetLastError = true)]
        static extern IntPtr SendMessageTimeout(IntPtr hWnd, int msg, IntPtr wParam, IntPtr lParam, uint fuFlags, uint uTimeout, out IntPtr lpdwResult);
        [DllImport("user32.dll")] static extern int GetWindowLong(IntPtr h, int key);
        [DllImport("user32.dll")] static extern int SetWindowLong(IntPtr h, int key, int value);
        [DllImport("user32.dll")] static extern bool SetWindowPos(IntPtr hWnd, IntPtr hWndInsertAfter, int X, int Y, int cx, int cy, uint uFlags);
        [DllImport("user32.dll")] static extern IntPtr WindowFromPoint(POINT pt);
        [DllImport("user32.dll")] static extern IntPtr GetAncestor(IntPtr hwnd, uint gaFlags);
        [DllImport("user32.dll", CharSet = CharSet.Unicode)] static extern int GetClassName(IntPtr hWnd, StringBuilder lpClassName, int nMaxCount);
        [DllImport("user32.dll")] static extern short GetAsyncKeyState(int vKey);
        [DllImport("dwmapi.dll")] static extern int DwmGetWindowAttribute(IntPtr hwnd, int dwAttribute, out int pvAttribute, int cbAttribute);
        [DllImport("user32.dll")] static extern bool GetCursorPos(out POINT pt);
        [DllImport("user32.dll")] static extern bool GetWindowRect(IntPtr hWnd, out RECT lpRect);
        [DllImport("user32.dll")] static extern IntPtr MonitorFromPoint(POINT pt, uint flags);
        [DllImport("user32.dll")] static extern bool GetMonitorInfo(IntPtr monitor, ref MONITORINFO info);
        [DllImport("user32.dll")] static extern bool RegisterHotKey(IntPtr hWnd, int id, uint modifiers, uint vk);
        [DllImport("user32.dll")] static extern bool UnregisterHotKey(IntPtr hWnd, int id);
        [DllImport("user32.dll")] static extern bool DestroyIcon(IntPtr hIcon);
        [DllImport("user32.dll", SetLastError = true)]
        static extern IntPtr SetWindowsHookEx(int idHook, LowLevelProc lpfn, IntPtr hMod, uint dwThreadId);
        [DllImport("user32.dll", SetLastError = true)]
        static extern bool UnhookWindowsHookEx(IntPtr hhk);
        [DllImport("user32.dll")]
        static extern IntPtr CallNextHookEx(IntPtr hhk, int nCode, IntPtr wParam, IntPtr lParam);
        [DllImport("kernel32.dll", CharSet = CharSet.Unicode)]
        static extern IntPtr GetModuleHandle(string lpModuleName);

        enum AnchorH { Center, Left, Right }
        enum AnchorV { Top, Bottom }

        const int FocusMessage = 0x8001, PassClickMessage = 0x8002, GiveBackMessage = 0x8003;
        const int WmActivate = 0x0006, WaActive = 1;
        const int WmSysCommand = 0x0112, ScMinimize = 0xF020, ScRestore = 0xF120;
        const int GwlStyle = -16, WsMinimizeBox = 0x00020000;
        const int DwmwaCloaked = 14, WsExTopmost = 0x00000008;
        const uint SwpNoSize = 0x0001, SwpNoMove = 0x0002, SwpNoZOrder = 0x0004, SwpNoActivate = 0x0010, SwpFrameChanged = 0x0020;
        const uint GaRoot = 2;
        const int VkTab = 0x09, VkMenu = 0x12, VkLWin = 0x5B, VkRWin = 0x5C;
        const int TaskbarActionNone = 0, TaskbarActionMinimize = 1, TaskbarActionRevealAutoHide = 2;
        const int WmHotkey = 0x0312, HotkeyId = 0x4643;
        const int WhKeyboardLl = 13, WhMouseLl = 14;
        const int WmKeyDown = 0x0100, WmSysKeyDown = 0x0104;
        const int WmMouseMove = 0x0200, WmLButtonDown = 0x0201, WmRButtonDown = 0x0204, WmMButtonDown = 0x0207;
        const uint ModAlt = 0x0001, ModControl = 0x0002, ModShift = 0x0004, ModNoRepeat = 0x4000, VkSpace = 0x20;
        const uint MonitorDefaultToPrimary = 1, MonitorDefaultToNearest = 2, GwHwndNext = 2;
        const double StandardWidth = 256, EditingWidth = 456, CompactWidth = 80, AutoHideLipWidth = 96;
        const int MaxHistory = 10;

        readonly uint selfPid = (uint)System.Diagnostics.Process.GetCurrentProcess().Id;
        readonly JavaScriptSerializer json = new JavaScriptSerializer();
        readonly Window window;
        readonly FrameworkElement contentArea, pill, pillInner, inputHost, chip;
        readonly TextBlock hint;
        readonly Border surface, ring;
        readonly Button stop, close, mic, dismiss;
        readonly ShapePath resultIcon, microphone;
        readonly TextBox input, message;
        readonly DispatcherTimer fade = new DispatcherTimer();
        readonly DispatcherTimer restoreClicks = new DispatcherTimer();
        readonly DispatcherTimer hoverLeaveTimer = new DispatcherTimer();
        readonly DispatcherTimer edgePoll = new DispatcherTimer();
        readonly Speech speech;
        readonly Marks marks = new Marks();
        readonly PanelSettings prefs;
        readonly ConnectionConfig connCfg;
        readonly ContextMenu menu = new ContextMenu();
        readonly LowLevelProc mouseHookProc;
        readonly LowLevelProc keyHookProc;

        readonly List<string> screenNames = new List<string>();
        readonly List<string> commandHistory = new List<string>();

        MenuItem pauseItem, reportItem, saveItem, screensMenu, clearItem, recentMenu;
        MenuItem relayStatusItem, controlStatusItem, hubStatusItem, hermesInstallItem, hotkeySubmenu, startupItem;
        readonly Dictionary<string, MenuItem> modeItems = new Dictionary<string, MenuItem>();
        readonly Dictionary<int, MenuItem> opacityItems = new Dictionary<int, MenuItem>();
        readonly Dictionary<string, MenuItem> dockItems = new Dictionary<string, MenuItem>();
        readonly Dictionary<int, MenuItem> toastItems = new Dictionary<int, MenuItem>();
        readonly Dictionary<int, MenuItem> speedItems = new Dictionary<int, MenuItem>();
        readonly Dictionary<int, MenuItem> typingItems = new Dictionary<int, MenuItem>();
        readonly Dictionary<int, MenuItem> timeoutItems = new Dictionary<int, MenuItem>();
        readonly Dictionary<string, MenuItem> captureSizeItems = new Dictionary<string, MenuItem>();
        readonly Dictionary<string, MenuItem> hotkeyItems = new Dictionary<string, MenuItem>();
        readonly Dictionary<string, MenuItem> voiceEngineItems = new Dictionary<string, MenuItem>();
        readonly Dictionary<string, MenuItem> langItems = new Dictionary<string, MenuItem>();

        MenuItem showTrayItem, closeToTrayItem, showTaskbarItem, topmostItem, startMinItem;
        MenuItem autoPauseItem, showMarksItem, soundDoneItem, trayNotifItem, autoMonitorItem, voiceAutoSendItem;

        Forms.NotifyIcon trayIcon;
        Drawing.Icon trayDrawingIcon;
        Forms.ToolStripMenuItem trayVoiceItem, trayPauseItem;

        IntPtr hwnd, previous, mouseHook, keyHook;
        bool mouseStartRecorded;
        int mouseStartX, mouseStartY, manualPauseFired;
        AnchorH anchorH = AnchorH.Center;
        AnchorV anchorV = AnchorV.Top;
        double anchorX, anchorY;
        Rect anchorArea = SystemParameters.WorkArea;
        bool working, paused = true, loading, failed, listening, saveScreenshots, reportReady;
        bool hovering, menuOpen, menuOpenedExpanded, autoHidden, inTray, minimizedToTaskbar, hotkeyRegistered, compactCollapsed;
        bool internalActivating, pendingDisplayHome;
        int taskbarHideToken;
        bool envHasKey, localMode;
        string activeRelay = "", launcherPath = "";
        bool controlEnabled = true, controlRunning, hermesInstalled, hubConnected;
        string controlBind = "127.0.0.1", controlUrl = "", controlToken = "", controlError = "";
        string hubEndpoint = "", hubError = "", deviceName = "";
        int controlPort = 9010;
        int historyIndex = -1;
        DateTime autoHideLeaveAt = DateTime.MinValue;
        DateTime focusHoldUntil = DateTime.MinValue;
        DateTime inputMonitorArmAt = DateTime.MinValue;
        DateTime taskbarToggleGuardUntil = DateTime.MinValue;
        int screen = 1, serial;
        string startup = "", pauseReason = null;

        T Part<T>(string id) { return (T)window.FindName(id); }
        bool Ko { get { return prefs.IsKorean(); } }
        string T(string ko, string en) { return L10n.T(Ko, ko, en); }

        [STAThread]
        static void Main() {
            Console.InputEncoding = new UTF8Encoding(false);
            Console.OutputEncoding = new UTF8Encoding(false);
            bool first;
            using (var singleton = new Mutex(true, @"Local\FlashCUA.Live.Panel", out first)) {
                if (!first) {
                    IntPtr app = FindWindow(null, "FlashCUA Live");
                    if (app != IntPtr.Zero) {
                        IntPtr res;
                        if (SendMessageTimeout(app, FocusMessage, IntPtr.Zero, IntPtr.Zero, 2, 500, out res) == IntPtr.Zero)
                            PostMessage(app, FocusMessage, IntPtr.Zero, IntPtr.Zero);
                        SetForegroundWindow(app);
                    }
                    return;
                }
                var application = new Application { ShutdownMode = ShutdownMode.OnMainWindowClose };
                var live = new Live();
                application.Run(live.window);
            }
        }

        Live() {
            Remember(GetForegroundWindow());
            prefs = ConfigStore.LoadPanel();
            connCfg = ConfigStore.LoadConnection();
            mouseHookProc = MouseHookCallback;
            keyHookProc = KeyHookCallback;

            using (Stream s = Assembly.GetExecutingAssembly().GetManifestResourceStream("Pill.xaml"))
                window = (Window)XamlReader.Load(s);
            contentArea = Part<FrameworkElement>("ContentArea");
            pill = Part<FrameworkElement>("Pill");
            surface = Part<Border>("Surface");
            pillInner = Part<FrameworkElement>("PillInner");
            inputHost = Part<FrameworkElement>("InputHost");
            ring = Part<Border>("FocusRing");
            chip = Part<FrameworkElement>("Chip");
            hint = Part<TextBlock>("Hint");
            input = Part<TextBox>("Instruction");
            message = Part<TextBox>("Message");
            close = Part<Button>("Close");
            stop = Part<Button>("Stop");
            mic = Part<Button>("Mic");
            dismiss = Part<Button>("Dismiss");
            microphone = Part<ShapePath>("Microphone");
            resultIcon = Part<ShapePath>("ResultIcon");

            speech = new Speech(window.Dispatcher, OnVoiceText, VoiceState, level => {
                var dot = Part<FrameworkElement>("Level");
                dot.Height = dot.Width = Math.Min(26, 14 + level * 0.25);
            }, () => Ko);

            menu.Opened += delegate {
                if (!menuOpen) {
                    menuOpenedExpanded = pill.ActualWidth > StandardWidth + 20 ||
                                         (window.IsActive && input.IsKeyboardFocused) ||
                                         input.Text.Length > 0;
                }
                menuOpen = true;
                if (clearItem != null) clearItem.IsEnabled = marks.Visible;
                RebuildRecentMenu();
                SyncMenuChecks();
                UpdateVisualState();
            };
            menu.Closed += delegate {
                menuOpen = false;
                menuOpenedExpanded = false;
                menu.PlacementTarget = null;
                menu.Placement = PlacementMode.MousePoint;
                autoHideLeaveAt = DateTime.UtcNow;
                UpdateVisualState();
            };

            window.SourceInitialized += delegate {
                hwnd = new WindowInteropHelper(window).Handle;
                HwndSource.FromHwnd(hwnd).AddHook(Hook);
                SyncTaskbarMinimizeStyle();
                taskbarToggleGuardUntil = DateTime.UtcNow.AddMilliseconds(400);
                marks.Prepare();
                SetupTray();
                ApplySettings(reposition: true);
                if (prefs.startMinimizedToTray) HideToTray();
                Send(new { kind = "open", hwnd = hwnd.ToInt64() });
                new Thread(Read) { IsBackground = true, Name = "Live events" }.Start();
            };
            window.StateChanged += OnWindowStateChanged;
            window.Closed += delegate {
                SetInputMonitor(false);
                speech.Off();
                marks.Close();
                edgePoll.Stop();
                hoverLeaveTimer.Stop();
                SetHotkey("off");
                DisposeTray();
            };
            window.SizeChanged += delegate { Place(); };
            window.PreviewKeyDown += KeyDown;
            window.Deactivated += delegate {
                focusHoldUntil = DateTime.MinValue;
                FocusManager.SetFocusedElement(window, null);
                UpdateVisualState();
            };
            window.Activated += delegate { UpdateVisualState(); };
            window.MouseEnter += delegate {
                hoverLeaveTimer.Stop();
                hovering = true;
                if (autoHidden) SetAutoHidden(false);
                Hover(true);
                UpdateVisualState();
            };
            window.MouseLeave += delegate {
                hoverLeaveTimer.Stop();
                hoverLeaveTimer.Interval = TimeSpan.FromMilliseconds(320);
                hoverLeaveTimer.Start();
            };
            hoverLeaveTimer.Tick += delegate {
                hoverLeaveTimer.Stop();
                if (window.IsMouseOver || menuOpen) return;
                hovering = false;
                autoHideLeaveAt = DateTime.UtcNow;
                Hover(false);
                UpdateVisualState();
            };
            edgePoll.Interval = TimeSpan.FromMilliseconds(80);
            edgePoll.Tick += EdgePollTick;

            input.TextChanged += delegate {
                hint.Visibility = input.Text.Length == 0 ? Visibility.Visible : Visibility.Collapsed;
                UpdateVisualState();
            };
            input.IsKeyboardFocusedChanged += delegate { UpdateVisualState(); };
            pill.MouseLeftButtonDown += Drag;
            stop.Click += delegate { Stop(); };
            close.Click += delegate {
                if (!paused) { Pause(); return; }
                if (prefs.minimizeToTrayOnClose) HideToTray();
                else window.Close();
            };
            mic.Click += delegate { ToggleVoice(); };
            fade.Tick += delegate { Chip(""); };
            restoreClicks.Tick += delegate { PassClick(false); };
            dismiss.Click += delegate { Chip(""); GiveBack(); };

            ApplyLocalizedStaticText();
            RebuildMenu();
        }

        void OpenSettingsMenu() {
            menuOpenedExpanded = pill.ActualWidth > StandardWidth + 20 ||
                                 (window.IsActive && input.IsKeyboardFocused) ||
                                 input.Text.Length > 0;
            menuOpen = true;
            menu.PlacementTarget = pill;
            menu.Placement = PlacementMode.Bottom;
            menu.IsOpen = true;
            if (!menu.IsOpen) {
                menuOpen = false;
                menuOpenedExpanded = false;
                menu.PlacementTarget = null;
                menu.Placement = PlacementMode.MousePoint;
                UpdateVisualState();
            }
        }

        void ApplyLocalizedStaticText() {
            hint.Text = T("컴퓨터에게 지시하기", "Control computer");
            AutomationProperties.SetName(input, hint.Text);
            stop.ToolTip = T("중지 (Esc)", "Stop (Esc)");
            AutomationProperties.SetName(stop, (string)stop.ToolTip);
            dismiss.ToolTip = T("닫기", "Dismiss");
            AutomationProperties.SetName(dismiss, (string)dismiss.ToolTip);
            mic.ToolTip = listening ? T("음성 중지", "Stop listening") : T("음성 입력", "Talk");
            AutomationProperties.SetName(mic, (string)mic.ToolTip);
        }

        // ---- Voice / Remote STT

        void ToggleVoice() {
            if (listening) {
                if (speech.IsRemoteActive) speech.FinishRemote();
                else speech.Off();
                return;
            }
            GiveBack();
            paused = false;
            State();
            if (prefs.voiceEngine == "remote") {
                string key = Dpapi.Unprotect(connCfg.stt_key_dpapi);
                speech.OnRemote(connCfg.stt_url, connCfg.stt_model, connCfg.stt_lang, key,
                    msg => Chip(msg, "", 0));
            } else {
                speech.On();
            }
        }

        void OnVoiceText(string text) {
            if (string.IsNullOrWhiteSpace(text)) return;
            if (prefs.voiceAutoSend) {
                Say(text);
            } else {
                RestoreFromTray(focus: true);
                input.Text = text.Trim();
                input.CaretIndex = input.Text.Length;
                Chip(T("음성 인식 완료 — 확인 후 Enter로 실행", "Transcribed — press Enter to run"), "", 4);
            }
        }

        // ---- Physical input auto-pause (active ONLY while working && prefs.autoPauseOnInput)

        void SetInputMonitor(bool enable) {
            bool want = enable && working && prefs.autoPauseOnInput;
            if (!want) {
                if (mouseHook != IntPtr.Zero) { UnhookWindowsHookEx(mouseHook); mouseHook = IntPtr.Zero; }
                if (keyHook != IntPtr.Zero) { UnhookWindowsHookEx(keyHook); keyHook = IntPtr.Zero; }
                mouseStartRecorded = false;
                return;
            }
            if (mouseHook != IntPtr.Zero && keyHook != IntPtr.Zero) return;
            manualPauseFired = 0;
            mouseStartRecorded = false;
            inputMonitorArmAt = DateTime.UtcNow.AddMilliseconds(500);
            IntPtr hMod = GetModuleHandle(null);
            if (mouseHook == IntPtr.Zero) mouseHook = SetWindowsHookEx(WhMouseLl, mouseHookProc, hMod, 0);
            if (keyHook == IntPtr.Zero) keyHook = SetWindowsHookEx(WhKeyboardLl, keyHookProc, hMod, 0);
            if (mouseHook == IntPtr.Zero || keyHook == IntPtr.Zero) {
                if (mouseHook != IntPtr.Zero) { UnhookWindowsHookEx(mouseHook); mouseHook = IntPtr.Zero; }
                if (keyHook != IntPtr.Zero) { UnhookWindowsHookEx(keyHook); keyHook = IntPtr.Zero; }
                Chip(T("물리 입력 자동 일시정지 훅 등록 실패 (Esc로 중지 가능)", "Manual-input auto-pause hook failed (use Esc to stop)"), "error", 5);
            }
        }

        bool PointInBar(POINT pt) {
            RECT r;
            if (hwnd == IntPtr.Zero || !GetWindowRect(hwnd, out r)) return false;
            return pt.X >= r.Left && pt.X <= r.Right && pt.Y >= r.Top && pt.Y <= r.Bottom;
        }

        void TriggerManualPause() {
            if (Interlocked.Exchange(ref manualPauseFired, 1) != 0) return;
            window.Dispatcher.BeginInvoke(new Action(() => {
                if (working) Pause(T("물리 입력 감지 — 일시정지됨", "Paused (manual input)"));
            }));
        }

        IntPtr MouseHookCallback(int nCode, IntPtr wParam, IntPtr lParam) {
            if (nCode >= 0 && working && prefs.autoPauseOnInput && DateTime.UtcNow >= inputMonitorArmAt) {
                int msg = wParam.ToInt32();
                var info = (MSLLHOOKSTRUCT)Marshal.PtrToStructure(lParam, typeof(MSLLHOOKSTRUCT));
                bool injected = (info.flags & 0x03) != 0;
                ulong extra = unchecked((ulong)info.dwExtraInfo.ToInt64());
                bool penTouch = (extra & 0xFFFFFF00UL) == 0xFF515700UL;
                if (!injected && !penTouch) {
                    if (msg == WmLButtonDown || msg == WmRButtonDown || msg == WmMButtonDown) {
                        if (!PointInBar(info.pt)) TriggerManualPause();
                    } else if (msg == WmMouseMove) {
                        if (!mouseStartRecorded) {
                            mouseStartX = info.pt.X;
                            mouseStartY = info.pt.Y;
                            mouseStartRecorded = true;
                        } else {
                            long dx = info.pt.X - mouseStartX;
                            long dy = info.pt.Y - mouseStartY;
                            if (dx * dx + dy * dy >= 28 * 28 && !PointInBar(info.pt))
                                TriggerManualPause();
                        }
                    }
                }
            }
            return CallNextHookEx(mouseHook, nCode, wParam, lParam);
        }

        IntPtr KeyHookCallback(int nCode, IntPtr wParam, IntPtr lParam) {
            if (nCode >= 0 && working && prefs.autoPauseOnInput && DateTime.UtcNow >= inputMonitorArmAt) {
                int msg = wParam.ToInt32();
                if (msg == WmKeyDown || msg == WmSysKeyDown) {
                    var info = (KBDLLHOOKSTRUCT)Marshal.PtrToStructure(lParam, typeof(KBDLLHOOKSTRUCT));
                    bool injected = (info.flags & 0x10) != 0;
                    if (!injected && info.vkCode != 0x1B) // Esc handled by native stop_key
                        TriggerManualPause();
                }
            }
            return CallNextHookEx(keyHook, nCode, wParam, lParam);
        }

        // ---- System tray icon

        static Drawing.Icon CreateTrayIcon() {
            try {
                string loc = Assembly.GetExecutingAssembly().Location;
                if (!string.IsNullOrEmpty(loc) && File.Exists(loc)) {
                    var extracted = Drawing.Icon.ExtractAssociatedIcon(loc);
                    if (extracted != null) return extracted;
                }
            } catch { }
            using (var bmp = new Drawing.Bitmap(32, 32))
            using (var g = Drawing.Graphics.FromImage(bmp)) {
                g.SmoothingMode = Drawing2D.SmoothingMode.AntiAlias;
                g.Clear(Drawing.Color.Transparent);
                using (var bg = new Drawing.SolidBrush(Drawing.Color.FromArgb(0, 105, 95)))
                    g.FillEllipse(bg, 1, 1, 30, 30);
                var bolt = new[] {
                    new Drawing.PointF(21, 4), new Drawing.PointF(9, 18), new Drawing.PointF(16, 18),
                    new Drawing.PointF(13, 28), new Drawing.PointF(24, 14), new Drawing.PointF(17, 14)
                };
                g.FillPolygon(Drawing.Brushes.White, bolt);
                IntPtr hIcon = bmp.GetHicon();
                try {
                    using (var temp = Drawing.Icon.FromHandle(hIcon))
                        return (Drawing.Icon)temp.Clone();
                } finally {
                    DestroyIcon(hIcon);
                }
            }
        }

        void SetupTray() {
            trayDrawingIcon = CreateTrayIcon();
            trayIcon = new Forms.NotifyIcon {
                Icon = trayDrawingIcon,
                Text = "FlashCUA Live",
                Visible = prefs.showTrayIcon
            };
            RebuildTrayMenu();
            trayIcon.MouseClick += (s, e) => {
                if (e.Button == Forms.MouseButtons.Left)
                    window.Dispatcher.BeginInvoke(new Action(ToggleFromTray));
            };
            trayIcon.MouseDoubleClick += (s, e) => {
                if (e.Button == Forms.MouseButtons.Left)
                    window.Dispatcher.BeginInvoke(new Action(RestoreAndFocus));
            };
        }

        void RebuildTrayMenu() {
            if (trayIcon == null) return;
            var old = trayIcon.ContextMenuStrip;
            var trayMenu = new Forms.ContextMenuStrip();
            var openItem = new Forms.ToolStripMenuItem(T("바 열기 및 입력", "Open & focus bar"));
            openItem.Click += delegate { window.Dispatcher.BeginInvoke(new Action(RestoreAndFocus)); };
            trayVoiceItem = new Forms.ToolStripMenuItem(listening ? T("음성 중지", "Stop voice") : T("음성 입력 시작", "Start voice"));
            trayVoiceItem.Click += delegate {
                window.Dispatcher.BeginInvoke(new Action(() => {
                    if (!listening) RestoreFromTray(focus: false);
                    ToggleVoice();
                }));
            };
            trayPauseItem = new Forms.ToolStripMenuItem(T("일시정지", "Pause"));
            trayPauseItem.Enabled = !paused;
            trayPauseItem.Click += delegate { window.Dispatcher.BeginInvoke(new Action(() => Pause())); };

            var trayModes = new Forms.ToolStripMenuItem(T("표시 방식", "Display mode"));
            foreach (var pair in new[] {
                Tuple.Create(T("기본 바", "Standard bar"), "standard"),
                Tuple.Create(T("작은 아이콘 (유휴 시)", "Compact mic icon (idle)"), "compact"),
                Tuple.Create(T("상단 자동 숨김", "Auto-hide at top"), "autohide")
            }) {
                string m = pair.Item2;
                var sub = new Forms.ToolStripMenuItem(pair.Item1);
                sub.Click += delegate {
                    window.Dispatcher.BeginInvoke(new Action(() => {
                        prefs.displayMode = m;
                        if (m == "autohide" && prefs.dockPosition == "bottom_center")
                            prefs.dockPosition = "top_center";
                        ConfigStore.SavePanel(prefs);
                        RestoreFromTray(focus: false);
                        ApplySettings(reposition: m == "autohide");
                    }));
                };
                trayModes.DropDownItems.Add(sub);
            }

            var trayOpacity = new Forms.ToolStripMenuItem(T("투명도 (유휴)", "Transparency (idle)"));
            foreach (int pct in new[] { 0, 20, 40, 60, 80 }) {
                int chosen = pct;
                string label = pct == 0 ? T("0% (불투명)", "0% (Solid)") : pct + "%";
                var sub = new Forms.ToolStripMenuItem(label);
                sub.Click += delegate {
                    window.Dispatcher.BeginInvoke(new Action(() => {
                        prefs.transparencyPercent = chosen;
                        ConfigStore.SavePanel(prefs);
                        ApplySettings(reposition: false);
                    }));
                };
                trayOpacity.DropDownItems.Add(sub);
            }

            var connItem = new Forms.ToolStripMenuItem(T("릴레이 연결 설정…", "Relay connection…"));
            connItem.Click += delegate { window.Dispatcher.BeginInvoke(new Action(OpenRelayDialog)); };

            var quitItem = new Forms.ToolStripMenuItem(T("종료", "Quit Live"));
            quitItem.Click += delegate { window.Dispatcher.BeginInvoke(new Action(window.Close)); };

            trayMenu.Items.AddRange(new Forms.ToolStripItem[] {
                openItem, trayVoiceItem, trayPauseItem,
                new Forms.ToolStripSeparator(), trayModes, trayOpacity, connItem,
                new Forms.ToolStripSeparator(), quitItem
            });
            trayIcon.ContextMenuStrip = trayMenu;
            if (old != null) old.Dispose();
        }

        void DisposeTray() {
            if (trayIcon != null) {
                trayIcon.Visible = false;
                if (trayIcon.ContextMenuStrip != null) trayIcon.ContextMenuStrip.Dispose();
                trayIcon.Dispose();
                trayIcon = null;
            }
            if (trayDrawingIcon != null) {
                trayDrawingIcon.Dispose();
                trayDrawingIcon = null;
            }
        }

        bool IsBarHidden() {
            return inTray || minimizedToTaskbar || !window.IsVisible || window.WindowState == WindowState.Minimized;
        }

        void SyncTaskbarMinimizeStyle() {
            if (hwnd == IntPtr.Zero) return;
            int style = GetWindowLong(hwnd, GwlStyle);
            int next = prefs.showInTaskbar ? (style | WsMinimizeBox) : (style & ~WsMinimizeBox);
            if (next != style) {
                SetWindowLong(hwnd, GwlStyle, next);
                SetWindowPos(hwnd, IntPtr.Zero, 0, 0, 0, 0,
                    SwpNoMove | SwpNoSize | SwpNoZOrder | SwpNoActivate | SwpFrameChanged);
            }
        }

        static string GetWindowClassName(IntPtr w) {
            if (w == IntPtr.Zero) return "";
            var sb = new StringBuilder(128);
            int len = GetClassName(w, sb, sb.Capacity);
            return len > 0 ? sb.ToString(0, len) : "";
        }

        static bool IsTaskbarWindow(IntPtr w) {
            if (w == IntPtr.Zero) return false;
            IntPtr root = GetAncestor(w, GaRoot);
            if (root == IntPtr.Zero) root = w;
            string cls = GetWindowClassName(root);
            return cls == "Shell_TrayWnd" || cls == "Shell_SecondaryTrayWnd";
        }

        static bool IsSwitcherWindow(IntPtr w) {
            if (w == IntPtr.Zero) return false;
            IntPtr root = GetAncestor(w, GaRoot);
            if (root == IntPtr.Zero) root = w;
            string cls = GetWindowClassName(root);
            return cls == "XamlExplorerHostIslandWindow" || cls == "MultitaskingViewFrame" || cls == "TaskSwitcherWnd";
        }

        static bool IsCloakedWindow(IntPtr w) {
            if (w == IntPtr.Zero) return false;
            try {
                int cloaked = 0;
                return DwmGetWindowAttribute(w, DwmwaCloaked, out cloaked, sizeof(int)) == 0 && cloaked != 0;
            } catch {
                return false;
            }
        }

        bool IsOwnProcessWindow(IntPtr w) {
            if (w == IntPtr.Zero) return false;
            uint pid;
            GetWindowThreadProcessId(w, out pid);
            return pid != 0 && pid == selfPid;
        }

        static bool IsPointOnTaskbar(POINT pt) {
            IntPtr under = WindowFromPoint(pt);
            return under != IntPtr.Zero && IsTaskbarWindow(under);
        }

        internal static int EvaluateTaskbarActivateAction(
            int activateKind,
            bool showInTaskbar,
            bool internalActivating,
            bool inTray,
            bool minimizedToTaskbar,
            bool isVisible,
            bool isMinimizedState,
            bool autoHidden,
            bool guardActive,
            bool ownProcessDeactivated,
            bool switcherDeactivated,
            bool iconicDeactivated,
            bool modifierHeld,
            bool cursorOnTaskbar) {
            if (activateKind != WaActive) return TaskbarActionNone;
            if (!showInTaskbar || internalActivating || inTray || minimizedToTaskbar) return TaskbarActionNone;
            if (!isVisible || isMinimizedState || guardActive) return TaskbarActionNone;
            if (ownProcessDeactivated || switcherDeactivated || iconicDeactivated || modifierHeld) return TaskbarActionNone;
            if (!cursorOnTaskbar) return TaskbarActionNone;
            return autoHidden ? TaskbarActionRevealAutoHide : TaskbarActionMinimize;
        }

        int ClassifyTaskbarActivate(IntPtr deactivatedHwnd, int activateKind) {
            bool modifierHeld =
                (GetAsyncKeyState(VkMenu) & 0x8000) != 0 ||
                (GetAsyncKeyState(VkTab) & 0x8000) != 0 ||
                (GetAsyncKeyState(VkLWin) & 0x8000) != 0 ||
                (GetAsyncKeyState(VkRWin) & 0x8000) != 0;
            bool iconicDeactivated = deactivatedHwnd != IntPtr.Zero && IsIconic(deactivatedHwnd);
            POINT pt;
            bool cursorOnTaskbar = GetCursorPos(out pt) && IsPointOnTaskbar(pt);
            return EvaluateTaskbarActivateAction(
                activateKind,
                prefs.showInTaskbar,
                internalActivating,
                inTray,
                minimizedToTaskbar,
                window.IsVisible,
                window.WindowState == WindowState.Minimized,
                autoHidden,
                DateTime.UtcNow < taskbarToggleGuardUntil,
                IsOwnProcessWindow(deactivatedHwnd),
                IsSwitcherWindow(deactivatedHwnd),
                iconicDeactivated,
                modifierHeld,
                cursorOnTaskbar);
        }

        void HideToTaskbarIfPending(int token) {
            if (token != taskbarHideToken || !minimizedToTaskbar || inTray || !prefs.showInTaskbar) return;
            HideToTaskbar();
        }

        void HideToTaskbar() {
            if (inTray || !prefs.showInTaskbar) return;
            menu.IsOpen = false;
            edgePoll.Stop();
            focusHoldUntil = DateTime.MinValue;
            minimizedToTaskbar = true;
            taskbarToggleGuardUntil = DateTime.UtcNow.AddMilliseconds(350);
            if (autoHidden) SetAutoHidden(false);
            GiveBack();
            if (window.WindowState != WindowState.Minimized)
                window.WindowState = WindowState.Minimized;
            SyncMenuChecks();
        }

        void OnWindowStateChanged(object sender, EventArgs e) {
            if (window.WindowState == WindowState.Minimized) {
                if (!prefs.showInTaskbar) {
                    RestoreFromTray(focus: false);
                    return;
                }
                minimizedToTaskbar = true;
                taskbarToggleGuardUntil = DateTime.UtcNow.AddMilliseconds(350);
                menu.IsOpen = false;
                edgePoll.Stop();
                focusHoldUntil = DateTime.MinValue;
                if (autoHidden) SetAutoHidden(false);
                if (GetForegroundWindow() == hwnd) GiveBack();
                SyncMenuChecks();
            } else if (window.WindowState == WindowState.Normal && minimizedToTaskbar) {
                minimizedToTaskbar = false;
                taskbarHideToken++;
                taskbarToggleGuardUntil = DateTime.UtcNow.AddMilliseconds(350);
                if (!inTray) FinishRestore(focus: true);
            }
        }

        void FinishRestore(bool focus) {
            bool prevInternal = internalActivating;
            internalActivating = true;
            try {
                if (autoHidden) SetAutoHidden(false);
                if (focus) {
                    focusHoldUntil = DateTime.UtcNow.AddMilliseconds(400);
                    SetCompactCollapsed(false);
                    inputHost.UpdateLayout();
                }
                if (pendingDisplayHome) {
                    pendingDisplayHome = false;
                    Home();
                } else {
                    Place();
                }
                if (prefs.displayMode == "autohide") {
                    autoHideLeaveAt = DateTime.UtcNow;
                    if (!edgePoll.IsEnabled) edgePoll.Start();
                }
                if (focus) {
                    if (hwnd != IntPtr.Zero) SetForegroundWindow(hwnd);
                    window.Activate();
                    input.Focus();
                    Keyboard.Focus(input);
                    if (!window.IsActive || !input.IsKeyboardFocused) {
                        hoverLeaveTimer.Stop();
                        hoverLeaveTimer.Interval = TimeSpan.FromMilliseconds(450);
                        hoverLeaveTimer.Start();
                    }
                }
            } finally {
                internalActivating = prevInternal;
            }
            SyncMenuChecks();
            UpdateVisualState();
        }

        void HideToTray() {
            if (!prefs.showTrayIcon) {
                prefs.showTrayIcon = true;
                ConfigStore.SavePanel(prefs);
            }
            if (trayIcon != null) trayIcon.Visible = true;
            menu.IsOpen = false;
            edgePoll.Stop();
            focusHoldUntil = DateTime.MinValue;
            taskbarHideToken++;
            inTray = true;
            minimizedToTaskbar = false;
            taskbarToggleGuardUntil = DateTime.UtcNow.AddMilliseconds(350);
            if (autoHidden) SetAutoHidden(false);
            GiveBack();
            window.Hide();
            SyncMenuChecks();
        }

        void RestoreFromTray(bool focus) {
            bool wasHidden = IsBarHidden();
            if (wasHidden) taskbarToggleGuardUntil = DateTime.UtcNow.AddMilliseconds(350);
            taskbarHideToken++;
            inTray = false;
            minimizedToTaskbar = false;
            bool prevInternal = internalActivating;
            internalActivating = true;
            try {
                if (!window.IsVisible) window.Show();
                if (window.WindowState == WindowState.Minimized) window.WindowState = WindowState.Normal;
                FinishRestore(focus);
            } finally {
                internalActivating = prevInternal;
            }
        }

        void RestoreAndFocus() { RestoreFromTray(focus: true); }

        void ToggleFromTray() {
            RememberForegroundOrTop(GetForegroundWindow());
            if (IsBarHidden() || autoHidden) RestoreAndFocus();
            else if (DateTime.UtcNow >= taskbarToggleGuardUntil) HideToTray();
        }

        // ---- Global hotkey presets

        void SetHotkey(string preset) {
            if (hwnd == IntPtr.Zero) return;
            if (hotkeyRegistered) {
                UnregisterHotKey(hwnd, HotkeyId);
                hotkeyRegistered = false;
            }
            uint mods = 0;
            if (preset == "ctrl_shift_space") mods = ModControl | ModShift | ModNoRepeat;
            else if (preset == "alt_shift_space") mods = ModAlt | ModShift | ModNoRepeat;
            else if (preset == "ctrl_alt_space") mods = ModControl | ModAlt | ModNoRepeat;
            if (mods != 0) hotkeyRegistered = RegisterHotKey(hwnd, HotkeyId, mods, VkSpace);
            if (hotkeySubmenu != null) {
                hotkeySubmenu.Header = (mods != 0 && !hotkeyRegistered)
                    ? T("전역 단축키 (충돌 — 다른 조합 선택)", "Global hotkey (conflict — pick another)")
                    : T("전역 단축키", "Global hotkey");
            }
        }

        void EnsureHwndHook() {
            IntPtr cur = new WindowInteropHelper(window).Handle;
            if (cur != IntPtr.Zero && cur != hwnd) {
                hwnd = cur;
                var src = HwndSource.FromHwnd(hwnd);
                if (src != null) src.AddHook(Hook);
                hotkeyRegistered = false;
                SetHotkey(prefs.hotkeyPreset);
            }
            SyncTaskbarMinimizeStyle();
        }

        // ---- Dialog triggers

        void OpenRelayDialog() {
            RestoreFromTray(focus: false);
            string prevRelay = connCfg.relay ?? "";
            string prevKey = connCfg.key_dpapi ?? "";
            string prevHub = connCfg.hub ?? "";
            string prevName = connCfg.device_name ?? "";
            if (SettingsDialogs.ShowRelayDialog(window, Ko, connCfg, activeRelay, envHasKey)) {
                bool connChanged =
                    !string.Equals(prevRelay, connCfg.relay ?? "", StringComparison.OrdinalIgnoreCase) ||
                    !string.Equals(prevKey, connCfg.key_dpapi ?? "", StringComparison.Ordinal) ||
                    !string.Equals(prevHub, connCfg.hub ?? "", StringComparison.OrdinalIgnoreCase);
                bool nameChanged = !string.Equals(prevName, connCfg.device_name ?? "", StringComparison.Ordinal);
                if (connChanged) {
                    activeRelay = connCfg.relay;
                    Send(new { kind = "reconnect", relay = connCfg.relay });
                    SyncMenuChecks();
                    Chip(string.IsNullOrWhiteSpace(connCfg.relay)
                        ? T("릴레이 설정 초기화됨", "Relay setting cleared")
                        : T("릴레이 적용됨: ", "Relay applied: ") + connCfg.relay, "", 4);
                } else if (nameChanged) {
                    deviceName = connCfg.device_name ?? "";
                    Send(new { kind = "device_name_changed" });
                    SyncMenuChecks();
                    Chip(T("PC 이름 변경됨: ", "PC name updated: ") +
                        (string.IsNullOrWhiteSpace(deviceName) ? Environment.MachineName : deviceName), "", 4);
                }
            }
        }

        void OpenSttDialog() {
            RestoreFromTray(focus: false);
            if (SettingsDialogs.ShowSttDialog(window, Ko, connCfg)) {
                if (!string.IsNullOrWhiteSpace(connCfg.stt_url)) {
                    prefs.voiceEngine = "remote";
                    ConfigStore.SavePanel(prefs);
                }
                SyncMenuChecks();
                Chip(T("원격 STT 설정 저장됨", "Remote STT settings saved"), "", 4);
            }
        }

        void OpenControlDialog() {
            RestoreFromTray(focus: false);
            var res = SettingsDialogs.ShowControlDialog(
                window, Ko, controlEnabled, controlBind, controlPort, controlUrl, controlToken, controlError,
                hubConnected, hubEndpoint, deviceName, hubError);
            if (res.saved) {
                Send(new {
                    kind = "control_config",
                    enabled = res.enabled,
                    bind = res.bind,
                    port = res.port,
                    rotate_token = res.rotateToken
                });
                Chip(res.enabled
                    ? T("제어 API 설정 적용됨", "Control API settings applied")
                    : T("제어 API 비활성화됨", "Control API disabled"), "", 4);
            }
        }

        // ---- Multi-level settings dropdown menu

        void RebuildMenu() {
            menu.Items.Clear();
            modeItems.Clear();
            opacityItems.Clear();
            dockItems.Clear();
            toastItems.Clear();
            speedItems.Clear();
            typingItems.Clear();
            timeoutItems.Clear();
            captureSizeItems.Clear();
            hotkeyItems.Clear();
            voiceEngineItems.Clear();
            langItems.Clear();

            // 1. Display mode
            var modeMenu = new MenuItem { Header = T("표시 방식", "Display mode") };
            foreach (var pair in new[] {
                Tuple.Create(T("기본 바", "Standard bar"), "standard"),
                Tuple.Create(T("작은 아이콘 (유휴 시)", "Compact mic icon (idle)"), "compact"),
                Tuple.Create(T("상단 자동 숨김", "Auto-hide at top"), "autohide")
            }) {
                string key = pair.Item2;
                var item = new MenuItem { Header = pair.Item1, IsCheckable = true };
                item.Click += delegate {
                    prefs.displayMode = key;
                    if (key == "autohide" && prefs.dockPosition == "bottom_center")
                        prefs.dockPosition = "top_center";
                    ConfigStore.SavePanel(prefs);
                    ApplySettings(reposition: key == "autohide");
                };
                modeItems[key] = item;
                modeMenu.Items.Add(item);
            }
            modeMenu.Items.Add(new Separator());
            var toTray = new MenuItem { Header = T("지금 트레이로 최소화", "Minimize to tray now") };
            toTray.Click += delegate { HideToTray(); };
            modeMenu.Items.Add(toTray);

            // 2. Transparency (0..80% clamped, never 100%)
            var opacityMenu = new MenuItem { Header = T("투명도 (유휴 시)", "Transparency (idle)") };
            foreach (int pct in new[] { 0, 20, 40, 60, 80 }) {
                int chosen = pct;
                string label = pct == 0 ? T("0% (불투명)", "0% (Solid)")
                    : (pct == 80 ? T("80% (최대)", "80% (Max)") : pct + "%");
                var item = new MenuItem { Header = label, IsCheckable = true };
                item.Click += delegate {
                    prefs.transparencyPercent = chosen;
                    ConfigStore.SavePanel(prefs);
                    ApplySettings(reposition: false);
                };
                opacityItems[pct] = item;
                opacityMenu.Items.Add(item);
            }

            // 3. Dock position
            var dockMenu = new MenuItem { Header = T("도킹 위치", "Dock position") };
            foreach (var pair in new[] {
                Tuple.Create(T("상단 중앙", "Top center"), "top_center"),
                Tuple.Create(T("상단 왼쪽", "Top left"), "top_left"),
                Tuple.Create(T("상단 오른쪽", "Top right"), "top_right"),
                Tuple.Create(T("하단 중앙", "Bottom center"), "bottom_center")
            }) {
                string key = pair.Item2;
                var item = new MenuItem { Header = pair.Item1, IsCheckable = true };
                item.Click += delegate {
                    prefs.dockPosition = key;
                    if (key == "bottom_center" && prefs.displayMode == "autohide")
                        prefs.displayMode = "standard";
                    ConfigStore.SavePanel(prefs);
                    ApplySettings(reposition: false);
                    Home();
                };
                dockItems[key] = item;
                dockMenu.Items.Add(item);
            }
            dockMenu.Items.Add(new Separator());
            var snapNow = new MenuItem { Header = T("지금 도킹 위치로 정렬", "Snap to dock now") };
            snapNow.Click += delegate { Home(); };
            dockMenu.Items.Add(snapNow);

            // 4. Control & Safety (DeskDive-grade controls)
            var controlMenu = new MenuItem { Header = T("제어 및 안전", "Control & safety") };
            var captureSizeMenu = new MenuItem { Header = T("캡처 해상도", "Capture resolution") };
            foreach (var pair in new[] {
                Tuple.Create(T("자동 · 화면 비율 유지 (권장)", "Auto · preserve aspect ratio (recommended)"), ""),
                Tuple.Create(T("빠름 · 비율 유지 (~0.9MP)", "Fast · aspect-preserving (~0.9 MP)"), "fast"),
                Tuple.Create(T("균형 · 비율 유지 (~1.3MP)", "Balanced · aspect-preserving (~1.3 MP)"), "balanced"),
                Tuple.Create(T("고화질 · 비율 유지 (~2.1MP)", "High detail · aspect-preserving (~2.1 MP)"), "high"),
                Tuple.Create(T("초고화질 · 비율 유지 (~3.7MP)", "Ultra detail · aspect-preserving (~3.7 MP)"), "ultra")
            }) {
                string sz = pair.Item2;
                var item = new MenuItem { Header = pair.Item1, IsCheckable = true };
                item.Click += delegate { prefs.captureSize = sz; ConfigStore.SavePanel(prefs); SyncMenuChecks(); };
                captureSizeItems[sz] = item;
                captureSizeMenu.Items.Add(item);
            }
            var speedMenu = new MenuItem { Header = T("동작 속도", "Action speed") };
            foreach (var pair in new[] {
                Tuple.Create(T("빠름 (기본, 0ms)", "Fast (default, 0 ms)"), 0),
                Tuple.Create(T("보통 (120ms)", "Normal (120 ms)"), 120),
                Tuple.Create(T("느림 (350ms)", "Slow (350 ms)"), 350)
            }) {
                int ms = pair.Item2;
                var item = new MenuItem { Header = pair.Item1, IsCheckable = true };
                item.Click += delegate { prefs.actionDelayMs = ms; ConfigStore.SavePanel(prefs); SyncMenuChecks(); };
                speedItems[ms] = item;
                speedMenu.Items.Add(item);
            }
            var typingMenu = new MenuItem { Header = T("타이핑 속도", "Typing speed") };
            foreach (var pair in new[] {
                Tuple.Create(T("빠름 (1ms)", "Fast (1 ms)"), 1),
                Tuple.Create(T("보통 (15ms)", "Normal (15 ms)"), 15),
                Tuple.Create(T("느림 (40ms)", "Slow (40 ms)"), 40)
            }) {
                int ms = pair.Item2;
                var item = new MenuItem { Header = pair.Item1, IsCheckable = true };
                item.Click += delegate { prefs.typingMs = ms; ConfigStore.SavePanel(prefs); SyncMenuChecks(); };
                typingItems[ms] = item;
                typingMenu.Items.Add(item);
            }
            var timeoutMenu = new MenuItem { Header = T("작업 시간 제한", "Task timeout") };
            foreach (var pair in new[] {
                Tuple.Create(T("1분", "1 minute"), 60),
                Tuple.Create(T("3분", "3 minutes"), 180),
                Tuple.Create(T("5분 (기본)", "5 minutes (default)"), 300),
                Tuple.Create(T("10분", "10 minutes"), 600)
            }) {
                int sec = pair.Item2;
                var item = new MenuItem { Header = pair.Item1, IsCheckable = true };
                item.Click += delegate { prefs.timeoutSec = sec; ConfigStore.SavePanel(prefs); SyncMenuChecks(); };
                timeoutItems[sec] = item;
                timeoutMenu.Items.Add(item);
            }
            var toastMenu = new MenuItem { Header = T("결과 토스트 유지", "Result toast duration") };
            foreach (var pair in new[] {
                Tuple.Create(T("5초", "5 seconds"), 5),
                Tuple.Create(T("10초", "10 seconds"), 10),
                Tuple.Create(T("20초 (기본)", "20 seconds (default)"), 20),
                Tuple.Create(T("닫을 때까지 유지", "Stay until dismissed"), 0)
            }) {
                int sec = pair.Item2;
                var item = new MenuItem { Header = pair.Item1, IsCheckable = true };
                item.Click += delegate { prefs.resultDurationSec = sec; ConfigStore.SavePanel(prefs); SyncMenuChecks(); };
                toastItems[sec] = item;
                toastMenu.Items.Add(item);
            }
            autoPauseItem = new MenuItem { Header = T("물리 입력 감지 시 자동 일시정지", "Auto-pause on manual mouse/keyboard"), IsCheckable = true };
            autoPauseItem.Click += delegate {
                prefs.autoPauseOnInput = autoPauseItem.IsChecked;
                ConfigStore.SavePanel(prefs);
                SetInputMonitor(working);
                SyncMenuChecks();
            };
            showMarksItem = new MenuItem { Header = T("클릭·화살표 오버레이 표시", "Show click & arrow marks"), IsCheckable = true };
            showMarksItem.Click += delegate {
                prefs.showMarks = showMarksItem.IsChecked;
                if (!prefs.showMarks) marks.Clear();
                ConfigStore.SavePanel(prefs);
                SyncMenuChecks();
            };
            soundDoneItem = new MenuItem { Header = T("완료·오류 알림음", "Play sound on completion"), IsCheckable = true };
            soundDoneItem.Click += delegate { prefs.soundOnDone = soundDoneItem.IsChecked; ConfigStore.SavePanel(prefs); SyncMenuChecks(); };
            trayNotifItem = new MenuItem { Header = T("트레이 풍선 알림 (최소화 시)", "Tray balloon notifications"), IsCheckable = true };
            trayNotifItem.Click += delegate { prefs.trayNotifications = trayNotifItem.IsChecked; ConfigStore.SavePanel(prefs); SyncMenuChecks(); };

            foreach (var entry in new object[] {
                captureSizeMenu, speedMenu, typingMenu, timeoutMenu, toastMenu, new Separator(),
                autoPauseItem, showMarksItem, soundDoneItem, trayNotifItem
            })
                controlMenu.Items.Add(entry);

            // 5. Screen / Multi-monitor
            screensMenu = new MenuItem { Header = T("모니터 선택", "Screen") };
            autoMonitorItem = new MenuItem { Header = T("활성 창 모니터 자동 추적", "Auto-follow active monitor"), IsCheckable = true };
            autoMonitorItem.Click += delegate {
                prefs.autoFollowMonitor = autoMonitorItem.IsChecked;
                ConfigStore.SavePanel(prefs);
                SyncMenuChecks();
            };
            PopulateScreensMenu();

            // 6. Voice & STT
            var voiceMenu = new MenuItem { Header = T("음성 / STT", "Voice & STT") };
            foreach (var pair in new[] {
                Tuple.Create(T("Windows 로컬 음성", "Windows local speech"), "windows"),
                Tuple.Create(T("원격 STT (OpenAI 호환)", "Remote STT (OpenAI-compatible)"), "remote")
            }) {
                string eng = pair.Item2;
                var item = new MenuItem { Header = pair.Item1, IsCheckable = true };
                item.Click += delegate {
                    prefs.voiceEngine = eng;
                    ConfigStore.SavePanel(prefs);
                    SyncMenuChecks();
                    if (eng == "remote" && string.IsNullOrWhiteSpace(connCfg.stt_url)) OpenSttDialog();
                };
                voiceEngineItems[eng] = item;
                voiceMenu.Items.Add(item);
            }
            voiceMenu.Items.Add(new Separator());
            voiceAutoSendItem = new MenuItem { Header = T("음성 인식 후 바로 실행 (끄면 입력창 확인)", "Auto-send voice (off = fill input first)"), IsCheckable = true };
            voiceAutoSendItem.Click += delegate { prefs.voiceAutoSend = voiceAutoSendItem.IsChecked; ConfigStore.SavePanel(prefs); SyncMenuChecks(); };
            var cfgSttItem = new MenuItem { Header = T("원격 STT 서버 설정…", "Configure remote STT…") };
            cfgSttItem.Click += delegate { OpenSttDialog(); };
            voiceMenu.Items.Add(voiceAutoSendItem);
            voiceMenu.Items.Add(cfgSttItem);

            // 7. Connection (Relay & DPAPI Key) + Agent Integration
            var connMenu = new MenuItem { Header = T("연결 설정", "Connection") };
            relayStatusItem = new MenuItem { IsEnabled = false };
            var cfgRelayItem = new MenuItem { Header = T("릴레이 서버 / 키 설정…", "Configure relay server & key…") };
            cfgRelayItem.Click += delegate { OpenRelayDialog(); };
            connMenu.Items.Add(relayStatusItem);
            connMenu.Items.Add(cfgRelayItem);

            var agentMenu = new MenuItem { Header = T("에이전트 연동 (Hermes)", "Agent integration (Hermes)") };
            hubStatusItem = new MenuItem { IsEnabled = false };
            controlStatusItem = new MenuItem { IsEnabled = false };
            var cfgControlItem = new MenuItem { Header = T("제어 API / 원격 바인드 설정…", "Configure control API & remote bind…") };
            cfgControlItem.Click += delegate { OpenControlDialog(); };
            hermesInstallItem = new MenuItem { Header = T("헤르메스 플러그인 자동 설치 / 업데이트", "Install / update Hermes plugin") };
            hermesInstallItem.Click += delegate { Send(new { kind = "install_hermes_plugin" }); };
            agentMenu.Items.Add(hubStatusItem);
            agentMenu.Items.Add(controlStatusItem);
            agentMenu.Items.Add(cfgControlItem);
            agentMenu.Items.Add(new Separator());
            agentMenu.Items.Add(hermesInstallItem);

            // 8. Recent commands
            recentMenu = new MenuItem { Header = T("최근 명령", "Recent commands") };
            RebuildRecentMenu();

            // 9. Window & System
            var windowMenu = new MenuItem { Header = T("창 및 시스템", "Window & system") };
            showTrayItem = new MenuItem { Header = T("시스템 트레이 아이콘 표시", "Show system tray icon"), IsCheckable = true };
            showTrayItem.Click += delegate {
                prefs.showTrayIcon = showTrayItem.IsChecked;
                if (!prefs.showTrayIcon && inTray) RestoreFromTray(focus: false);
                ConfigStore.SavePanel(prefs);
                ApplySettings(reposition: false);
            };
            closeToTrayItem = new MenuItem { Header = T("일시정지 시 ×로 트레이 최소화", "Minimize to tray on × (when paused)"), IsCheckable = true };
            closeToTrayItem.Click += delegate {
                prefs.minimizeToTrayOnClose = closeToTrayItem.IsChecked;
                if (prefs.minimizeToTrayOnClose) prefs.showTrayIcon = true;
                ConfigStore.SavePanel(prefs);
                ApplySettings(reposition: false);
            };
            showTaskbarItem = new MenuItem { Header = T("작업 표시줄에 표시", "Show in taskbar"), IsCheckable = true };
            showTaskbarItem.Click += delegate {
                prefs.showInTaskbar = showTaskbarItem.IsChecked;
                if (!prefs.showInTaskbar) prefs.showTrayIcon = true;
                ConfigStore.SavePanel(prefs);
                ApplySettings(reposition: false);
            };
            topmostItem = new MenuItem { Header = T("항상 위에 표시", "Always on top"), IsCheckable = true };
            topmostItem.Click += delegate {
                prefs.alwaysOnTop = topmostItem.IsChecked;
                ConfigStore.SavePanel(prefs);
                ApplySettings(reposition: false);
            };
            hotkeySubmenu = new MenuItem { Header = T("전역 단축키", "Global hotkey") };
            foreach (var pair in new[] {
                Tuple.Create("Ctrl+Shift+Space", "ctrl_shift_space"),
                Tuple.Create("Alt+Shift+Space", "alt_shift_space"),
                Tuple.Create("Ctrl+Alt+Space", "ctrl_alt_space"),
                Tuple.Create(T("사용 안 함", "Off"), "off")
            }) {
                string preset = pair.Item2;
                var item = new MenuItem { Header = pair.Item1, IsCheckable = true };
                item.Click += delegate {
                    prefs.hotkeyPreset = preset;
                    prefs.globalHotkey = preset != "off";
                    ConfigStore.SavePanel(prefs);
                    ApplySettings(reposition: false);
                };
                hotkeyItems[preset] = item;
                hotkeySubmenu.Items.Add(item);
            }
            startupItem = new MenuItem { Header = T("Windows 시작 시 자동 실행", "Start with Windows"), IsCheckable = true };
            startupItem.Click += delegate {
                bool want = startupItem.IsChecked;
                if (!StartupReg.SetEnabled(want, launcherPath)) {
                    startupItem.IsChecked = StartupReg.IsEnabled();
                    Chip(T("자동 실행은 FlashCUA.exe 실행 환경에서만 등록 가능함", "Startup registration requires FlashCUA.exe"), "error", 5);
                }
            };
            startMinItem = new MenuItem { Header = T("실행 시 트레이로 조용히 시작", "Start minimized to tray"), IsCheckable = true };
            startMinItem.Click += delegate {
                prefs.startMinimizedToTray = startMinItem.IsChecked;
                if (prefs.startMinimizedToTray) prefs.showTrayIcon = true;
                ConfigStore.SavePanel(prefs);
                ApplySettings(reposition: false);
            };
            var langMenu = new MenuItem { Header = T("언어 / Language", "Language / 언어") };
            foreach (var pair in new[] {
                Tuple.Create("자동 (Auto)", "auto"),
                Tuple.Create("한국어", "ko"),
                Tuple.Create("English", "en")
            }) {
                string code = pair.Item2;
                var item = new MenuItem { Header = pair.Item1, IsCheckable = true };
                item.Click += delegate {
                    prefs.language = code;
                    ConfigStore.SavePanel(prefs);
                    ApplyLocalizedStaticText();
                    RebuildMenu();
                    RebuildTrayMenu();
                    SyncMenuChecks();
                };
                langItems[code] = item;
                langMenu.Items.Add(item);
            }
            foreach (var entry in new object[] {
                showTrayItem, closeToTrayItem, showTaskbarItem, topmostItem, new Separator(),
                hotkeySubmenu, startupItem, startMinItem, new Separator(), langMenu
            })
                windowMenu.Items.Add(entry);

            // 10. Session
            var sessionMenu = new MenuItem { Header = T("세션", "Session") };
            saveItem = new MenuItem { Header = T("스크린샷 저장", "Save screenshots"), IsCheckable = true, IsChecked = saveScreenshots };
            saveItem.Click += delegate { saveScreenshots = saveItem.IsChecked; };
            clearItem = new MenuItem { Header = T("오버레이 마크 지우기", "Clear marks") };
            clearItem.Click += delegate { marks.Clear(); };
            reportItem = new MenuItem { Header = T("실행 리포트 보기", "View report"), IsEnabled = reportReady };
            reportItem.Click += delegate { Send(new { kind = "report" }); };
            pauseItem = new MenuItem { Header = T("일시정지", "Pause"), IsEnabled = !paused };
            pauseItem.Click += delegate { Pause(); };
            foreach (var entry in new object[] { saveItem, clearItem, reportItem, pauseItem })
                sessionMenu.Items.Add(entry);

            var quit = new MenuItem { Header = T("종료", "Quit Live") };
            quit.Click += delegate { window.Close(); };

            foreach (var entry in new object[] {
                modeMenu, opacityMenu, dockMenu, new Separator(),
                controlMenu, screensMenu, voiceMenu, connMenu, agentMenu, recentMenu, new Separator(),
                windowMenu, sessionMenu, new Separator(), quit
            })
                menu.Items.Add(entry);

            window.ContextMenu = menu;
            pill.ContextMenu = menu;
            input.ContextMenu = menu;
            mic.ContextMenu = menu;
            SyncMenuChecks();
        }

        void PopulateScreensMenu() {
            if (screensMenu == null) return;
            screensMenu.Items.Clear();
            screensMenu.Items.Add(autoMonitorItem);
            if (screenNames.Count > 0) screensMenu.Items.Add(new Separator());
            for (int i = 0; i < screenNames.Count; i++) {
                int choice = i + 1;
                var item = new MenuItem { Header = screenNames[i], IsCheckable = true, IsChecked = choice == screen };
                item.Click += delegate {
                    if (working) return;
                    prefs.autoFollowMonitor = false;
                    ConfigStore.SavePanel(prefs);
                    if (choice != screen) {
                        Pause();
                        screen = choice;
                    }
                    SyncMenuChecks();
                };
                screensMenu.Items.Add(item);
            }
            screensMenu.Visibility = screenNames.Count < 2 ? Visibility.Collapsed : Visibility.Visible;
        }

        void RebuildRecentMenu() {
            if (recentMenu == null) return;
            recentMenu.Items.Clear();
            if (commandHistory.Count == 0) {
                recentMenu.Items.Add(new MenuItem { Header = T("(기록 없음)", "(Empty)"), IsEnabled = false });
                return;
            }
            for (int i = commandHistory.Count - 1; i >= 0; i--) {
                string cmd = commandHistory[i];
                string label = cmd.Length > 42 ? cmd.Substring(0, 42) + "…" : cmd;
                var item = new MenuItem { Header = label };
                item.Click += delegate {
                    RestoreFromTray(focus: true);
                    input.Text = cmd;
                    input.CaretIndex = input.Text.Length;
                };
                recentMenu.Items.Add(item);
            }
            recentMenu.Items.Add(new Separator());
            var clearHist = new MenuItem { Header = T("기록 비우기", "Clear history") };
            clearHist.Click += delegate { commandHistory.Clear(); historyIndex = -1; RebuildRecentMenu(); };
            recentMenu.Items.Add(clearHist);
        }

        void SyncMenuChecks() {
            foreach (var kv in modeItems) kv.Value.IsChecked = kv.Key == prefs.displayMode;
            foreach (var kv in opacityItems) kv.Value.IsChecked = kv.Key == prefs.transparencyPercent;
            foreach (var kv in dockItems) kv.Value.IsChecked = kv.Key == prefs.dockPosition;
            foreach (var kv in toastItems) kv.Value.IsChecked = kv.Key == prefs.resultDurationSec;
            foreach (var kv in speedItems) kv.Value.IsChecked = kv.Key == prefs.actionDelayMs;
            foreach (var kv in typingItems) kv.Value.IsChecked = kv.Key == prefs.typingMs;
            foreach (var kv in timeoutItems) kv.Value.IsChecked = kv.Key == prefs.timeoutSec;
            foreach (var kv in captureSizeItems) kv.Value.IsChecked = kv.Key == prefs.captureSize;
            foreach (var kv in hotkeyItems) kv.Value.IsChecked = kv.Key == prefs.hotkeyPreset;
            foreach (var kv in voiceEngineItems) kv.Value.IsChecked = kv.Key == prefs.voiceEngine;
            foreach (var kv in langItems) kv.Value.IsChecked = kv.Key == prefs.language;

            if (showTrayItem != null) showTrayItem.IsChecked = prefs.showTrayIcon;
            if (closeToTrayItem != null) closeToTrayItem.IsChecked = prefs.minimizeToTrayOnClose;
            if (showTaskbarItem != null) showTaskbarItem.IsChecked = prefs.showInTaskbar;
            if (topmostItem != null) topmostItem.IsChecked = prefs.alwaysOnTop;
            if (startMinItem != null) startMinItem.IsChecked = prefs.startMinimizedToTray;
            if (startupItem != null) {
                startupItem.IsEnabled = !string.IsNullOrWhiteSpace(launcherPath);
                startupItem.IsChecked = StartupReg.IsEnabled();
            }
            if (autoPauseItem != null) autoPauseItem.IsChecked = prefs.autoPauseOnInput;
            if (showMarksItem != null) showMarksItem.IsChecked = prefs.showMarks;
            if (soundDoneItem != null) soundDoneItem.IsChecked = prefs.soundOnDone;
            if (trayNotifItem != null) trayNotifItem.IsChecked = prefs.trayNotifications;
            if (autoMonitorItem != null) autoMonitorItem.IsChecked = prefs.autoFollowMonitor;
            if (voiceAutoSendItem != null) voiceAutoSendItem.IsChecked = prefs.voiceAutoSend;
            if (saveItem != null) { saveItem.IsChecked = saveScreenshots; saveItem.IsEnabled = !working; }
            if (screensMenu != null) {
                screensMenu.IsEnabled = !working;
                int idx = 0;
                foreach (object obj in screensMenu.Items) {
                    var mi = obj as MenuItem;
                    if (mi != null && mi != autoMonitorItem) {
                        idx++;
                        mi.IsChecked = idx == screen;
                    }
                }
            }
            if (pauseItem != null) pauseItem.IsEnabled = !paused;
            if (reportItem != null) reportItem.IsEnabled = reportReady;
            if (relayStatusItem != null) {
                string shown = !string.IsNullOrWhiteSpace(activeRelay) ? activeRelay : connCfg.relay;
                if (localMode) relayStatusItem.Header = T("모드: 로컬 서버", "Mode: Local server");
                else if (!string.IsNullOrWhiteSpace(shown)) relayStatusItem.Header = T("릴레이: ", "Relay: ") + shown;
                else relayStatusItem.Header = T("릴레이: 미설정", "Relay: Not configured");
            }
            if (hubStatusItem != null) {
                string dn = !string.IsNullOrWhiteSpace(deviceName) ? deviceName : Environment.MachineName;
                if (!controlEnabled)
                    hubStatusItem.Header = T("허브: 비활성 (에이전트 연동 꺼짐)", "Hub: Off (agent integration disabled)");
                else if (hubConnected && !string.IsNullOrWhiteSpace(hubEndpoint))
                    hubStatusItem.Header = T("허브 연결됨: ", "Hub connected: ") + dn + " (" + hubEndpoint + ")";
                else if (!string.IsNullOrWhiteSpace(hubError)) {
                    string shortErr = hubError.Length > 48 ? hubError.Substring(0, 48) + "…" : hubError;
                    hubStatusItem.Header = T("허브 오류: ", "Hub error: ") + shortErr;
                } else if (!string.IsNullOrWhiteSpace(hubEndpoint))
                    hubStatusItem.Header = T("허브 대기 중: ", "Hub waiting: ") + hubEndpoint;
                else
                    hubStatusItem.Header = T("허브: 미연결", "Hub: Not connected");
            }
            if (controlStatusItem != null) {
                if (!controlEnabled) controlStatusItem.Header = T("제어 API: 꺼짐", "Control API: Off");
                else if (controlRunning && !string.IsNullOrWhiteSpace(controlUrl))
                    controlStatusItem.Header = "API: " + controlUrl;
                else if (!string.IsNullOrWhiteSpace(controlError))
                    controlStatusItem.Header = T("API 오류: ", "API error: ") + controlError;
                else controlStatusItem.Header = T("제어 API: 시작 중…", "Control API: Starting…");
            }
            if (hermesInstallItem != null) {
                hermesInstallItem.Header = hermesInstalled
                    ? T("헤르메스 플러그인 업데이트 (설치됨)", "Update Hermes plugin (installed)")
                    : T("헤르메스 플러그인 자동 설치", "Install Hermes plugin automatically");
            }

            string closeAction = !paused
                ? T("일시정지", "Pause")
                : (prefs.minimizeToTrayOnClose ? T("트레이로 최소화", "Minimize to tray") : T("종료", "Quit Live"));
            close.ToolTip = closeAction;
            AutomationProperties.SetName(close, closeAction);
            if (trayVoiceItem != null) trayVoiceItem.Text = listening ? T("음성 중지", "Stop voice") : T("음성 입력 시작", "Start voice");
            if (trayPauseItem != null) trayPauseItem.Enabled = !paused;
        }

        void ApplySettings(bool reposition) {
            string prevDock = prefs.dockPosition;
            prefs.Clamp();
            if (prefs.dockPosition != prevDock) ConfigStore.SavePanel(prefs);
            if (window.Topmost != prefs.alwaysOnTop) window.Topmost = prefs.alwaysOnTop;
            if (window.ShowInTaskbar != prefs.showInTaskbar) {
                if (!prefs.showInTaskbar && (minimizedToTaskbar || window.WindowState == WindowState.Minimized))
                    RestoreFromTray(focus: false);
                window.ShowInTaskbar = prefs.showInTaskbar;
                EnsureHwndHook();
            }
            SyncTaskbarMinimizeStyle();
            if (trayIcon != null) trayIcon.Visible = prefs.showTrayIcon || inTray;
            SetHotkey(prefs.hotkeyPreset);
            SetInputMonitor(working);
            if (prefs.displayMode == "autohide") {
                if (reposition) Home();
                autoHideLeaveAt = DateTime.UtcNow;
                if (!IsBarHidden()) edgePoll.Start();
            } else {
                edgePoll.Stop();
                if (autoHidden) SetAutoHidden(false);
                if (reposition) Home();
            }
            SyncMenuChecks();
            UpdateVisualState();
        }

        // ---- IPC and window hook

        void Send(object data) {
            try { Console.WriteLine(json.Serialize(data)); }
            catch (IOException) { window.Close(); }
        }

        void Read() {
            try {
                string line;
                var decoder = new JavaScriptSerializer();
                while ((line = Console.ReadLine()) != null) {
                    var data = decoder.Deserialize<Dictionary<string, object>>(line);
                    window.Dispatcher.BeginInvoke(new Action(() => Update(data)));
                }
            } catch (IOException) { }
            finally { window.Dispatcher.BeginInvoke(new Action(window.Close)); }
        }

        IntPtr Hook(IntPtr h, int msg, IntPtr w, IntPtr l, ref bool handled) {
            if (msg == 0x21) RememberForegroundOrTop(GetForegroundWindow()); // WM_MOUSEACTIVATE
            if (msg == WmSysCommand) {
                int cmd = (int)(w.ToInt64() & 0xFFF0);
                if (cmd == ScMinimize) {
                    if (!prefs.showInTaskbar) {
                        handled = true;
                        return IntPtr.Zero;
                    }
                    minimizedToTaskbar = true;
                    taskbarToggleGuardUntil = DateTime.UtcNow.AddMilliseconds(350);
                    if (!IsUsableExternalTarget(previous)) RememberForegroundOrTop(IntPtr.Zero);
                    if (GetForegroundWindow() == hwnd) GiveBack();
                } else if (cmd == ScRestore) {
                    taskbarToggleGuardUntil = DateTime.UtcNow.AddMilliseconds(350);
                }
            }
            if (msg == WmActivate) {
                int act = (int)(w.ToInt64() & 0xffff);
                if (act != 0) {
                    RememberForegroundOrTop(l);
                    int action = ClassifyTaskbarActivate(l, act);
                    if (action == TaskbarActionMinimize) {
                        int token = ++taskbarHideToken;
                        minimizedToTaskbar = true;
                        taskbarToggleGuardUntil = DateTime.UtcNow.AddMilliseconds(350);
                        window.Dispatcher.BeginInvoke(new Action(() => HideToTaskbarIfPending(token)));
                    } else if (action == TaskbarActionRevealAutoHide) {
                        taskbarToggleGuardUntil = DateTime.UtcNow.AddMilliseconds(350);
                        window.Dispatcher.BeginInvoke(new Action(RestoreAndFocus));
                    }
                }
            }
            if (msg == 0x7e) { // WM_DISPLAYCHANGE
                window.Dispatcher.BeginInvoke(new Action(() => {
                    if (working || !paused) Pause();
                    if (IsBarHidden()) pendingDisplayHome = true;
                    else Home();
                    Send(new { kind = "screens" });
                }));
            }
            if (msg == FocusMessage) {
                taskbarHideToken++;
                taskbarToggleGuardUntil = DateTime.UtcNow.AddMilliseconds(400);
                RestoreAndFocus();
                Home();
                handled = true;
            }
            if (msg == WmHotkey && w.ToInt32() == HotkeyId) {
                RememberForegroundOrTop(GetForegroundWindow());
                if (IsBarHidden() || autoHidden || !window.IsActive || !input.IsKeyboardFocused)
                    RestoreAndFocus();
                else
                    GiveBack();
                handled = true;
            }
            if (msg == PassClickMessage) {
                PassClick(working && w != IntPtr.Zero, w.ToInt64() == 2);
                handled = true;
                return new IntPtr(1);
            }
            if (msg == GiveBackMessage) {
                handled = true;
                return new IntPtr(GiveBack() ? 1 : 0);
            }
            return IntPtr.Zero;
        }

        void PassClick(bool pass, bool pen = false) {
            const int ExStyle = -20, Transparent = 0x20;
            restoreClicks.Stop();
            int style = GetWindowLong(hwnd, ExStyle);
            int next = pass ? style | Transparent : style & ~Transparent;
            if (next != style) SetWindowLong(hwnd, ExStyle, next);
            if (pass) {
                restoreClicks.Interval = TimeSpan.FromMilliseconds(pen ? 80 : 250);
                restoreClicks.Start();
            }
        }
        bool IsExternalWindow(IntPtr w) {
            if (w == IntPtr.Zero || w == hwnd || !IsWindow(w) || !IsWindowVisible(w)) return false;
            uint pid;
            GetWindowThreadProcessId(w, out pid);
            return pid != 0 && pid != selfPid;
        }
        bool IsUsableExternalTarget(IntPtr w) {
            if (!IsExternalWindow(w) || IsIconic(w)) return false;
            if (IsTaskbarWindow(w) || IsSwitcherWindow(w) || IsCloakedWindow(w)) return false;
            if (w == GetShellWindow()) return false;
            int ex = GetWindowLong(w, -20);
            if ((ex & 0x08000080) != 0) return false; // skip WS_EX_TOOLWINDOW | WS_EX_NOACTIVATE
            RECT r;
            return GetWindowRect(w, out r) && (r.Right - r.Left) > 0 && (r.Bottom - r.Top) > 0;
        }
        IntPtr FindTopExternalWindow() {
            IntPtr topmostFallback = IntPtr.Zero;
            int hops = 0;
            for (IntPtr w = GetTopWindow(IntPtr.Zero); w != IntPtr.Zero && hops < 512; w = GetWindow(w, GwHwndNext), hops++) {
                if (!IsUsableExternalTarget(w)) continue;
                int ex = GetWindowLong(w, -20);
                if ((ex & WsExTopmost) == 0) return w;
                if (topmostFallback == IntPtr.Zero) topmostFallback = w;
            }
            return topmostFallback;
        }
        void Remember(IntPtr w) {
            if (IsUsableExternalTarget(w)) previous = w;
        }
        void RememberForegroundOrTop(IntPtr candidate) {
            if (IsUsableExternalTarget(candidate)) {
                previous = candidate;
                return;
            }
            IntPtr top = FindTopExternalWindow();
            if (top != IntPtr.Zero) previous = top;
        }
        bool GiveBack() {
            focusHoldUntil = DateTime.MinValue;
            if (GetForegroundWindow() != hwnd) return true;
            Keyboard.ClearFocus();
            if (IsUsableExternalTarget(previous))
                SetForegroundWindow(previous);
            if (GetForegroundWindow() == hwnd) {
                IntPtr top = FindTopExternalWindow();
                if (top != IntPtr.Zero) {
                    SetForegroundWindow(top);
                    if (GetForegroundWindow() != hwnd) previous = top;
                }
            }
            if (GetForegroundWindow() == hwnd) {
                IntPtr shell = GetShellWindow();
                if (shell != IntPtr.Zero && shell != hwnd) SetForegroundWindow(shell);
            }
            if (GetForegroundWindow() == hwnd) {
                IntPtr tray = FindWindow("Shell_TrayWnd", null);
                if (tray != IntPtr.Zero && tray != hwnd) SetForegroundWindow(tray);
            }
            UpdateVisualState();
            return GetForegroundWindow() != hwnd;
        }

        // ---- Positioning, edge-anchored docking, DPI-aware monitor bounds, and top-edge auto-hide

        Matrix GetFromDeviceMatrix() {
            var src = PresentationSource.FromVisual(window);
            if (src != null && src.CompositionTarget != null)
                return src.CompositionTarget.TransformFromDevice;
            return Matrix.Identity;
        }

        Rect CurrentMonitorWorkAreaDip() {
            var pt = new POINT { X = 0, Y = 0 };
            bool hasPos = window.IsLoaded && !IsBarHidden() && window.ActualWidth > 0 && window.ActualHeight > 0;
            if (hasPos) {
                var src = PresentationSource.FromVisual(window);
                if (src != null && src.CompositionTarget != null) {
                    var toDev = src.CompositionTarget.TransformToDevice;
                    double cx = window.Left + window.ActualWidth / 2;
                    double cy = window.Top + Math.Min(window.ActualHeight / 2, 24);
                    var devPt = toDev.Transform(new WpfPoint(cx, cy));
                    pt.X = (int)Math.Round(devPt.X);
                    pt.Y = (int)Math.Round(devPt.Y);
                }
            }
            IntPtr mon = MonitorFromPoint(pt, hasPos ? MonitorDefaultToNearest : MonitorDefaultToPrimary);
            var mi = new MONITORINFO { cbSize = Marshal.SizeOf(typeof(MONITORINFO)) };
            if (mon != IntPtr.Zero && GetMonitorInfo(mon, ref mi)) {
                var m = GetFromDeviceMatrix();
                var tl = m.Transform(new WpfPoint(mi.rcWork.Left, mi.rcWork.Top));
                var br = m.Transform(new WpfPoint(mi.rcWork.Right, mi.rcWork.Bottom));
                return new Rect(tl, br);
            }
            return SystemParameters.WorkArea;
        }

        void Home() {
            Rect area = CurrentMonitorWorkAreaDip();
            anchorArea = area;
            switch (prefs.dockPosition) {
                case "top_left":
                    anchorH = AnchorH.Left;
                    anchorV = AnchorV.Top;
                    anchorX = area.Left + 8;
                    anchorY = area.Top;
                    break;
                case "top_right":
                    anchorH = AnchorH.Right;
                    anchorV = AnchorV.Top;
                    anchorX = area.Right - 8;
                    anchorY = area.Top;
                    break;
                case "bottom_center":
                    anchorH = AnchorH.Center;
                    anchorV = AnchorV.Bottom;
                    anchorX = area.Left + area.Width / 2;
                    anchorY = area.Bottom;
                    break;
                default:
                    anchorH = AnchorH.Center;
                    anchorV = AnchorV.Top;
                    anchorX = area.Left + area.Width / 2;
                    anchorY = area.Top;
                    break;
            }
            Place();
        }

        void Place() {
            if (IsBarHidden()) return;
            double w = window.ActualWidth;
            double h = window.ActualHeight;
            double left;
            if (anchorH == AnchorH.Left) left = anchorX;
            else if (anchorH == AnchorH.Right) left = anchorX - w;
            else left = anchorX - w / 2;

            double top = anchorV == AnchorV.Bottom ? anchorY - h : anchorY;

            if (anchorArea.Width > 0 && anchorArea.Height > 0 && w > 0 && h > 0) {
                if (left + w > anchorArea.Right) left = anchorArea.Right - w;
                if (left < anchorArea.Left) left = anchorArea.Left;
                if (top + h > anchorArea.Bottom) top = anchorArea.Bottom - h;
                if (top < anchorArea.Top) top = anchorArea.Top;
            }
            window.Left = Math.Round(left);
            window.Top = Math.Round(top);
        }

        bool IsBusyOrInteracting() {
            bool editing = window.IsActive && input.IsKeyboardFocused;
            bool focusPending = DateTime.UtcNow < focusHoldUntil;
            return working || listening || editing || focusPending || hovering || menuOpen ||
                   input.Text.Length > 0 || chip.Visibility == Visibility.Visible;
        }

        void SetAutoHidden(bool hide) {
            if (autoHidden == hide) return;
            autoHidden = hide;
            contentArea.Margin = hide ? new Thickness(12, 0, 12, 0) : new Thickness(12, 10, 12, 14);
            pillInner.Visibility = hide ? Visibility.Collapsed : Visibility.Visible;
            pill.MinHeight = hide ? 6 : 40;
            pill.Height = hide ? 6 : Double.NaN;
            surface.CornerRadius = hide ? new CornerRadius(0, 0, 6, 6) : new CornerRadius(20);
            ring.CornerRadius = hide ? new CornerRadius(0, 0, 6, 6) : new CornerRadius(20);
            close.Visibility = hide ? Visibility.Collapsed : Visibility.Visible;
            Place();
            UpdateVisualState();
        }

        void EdgePollTick(object sender, EventArgs e) {
            if (prefs.displayMode != "autohide" || IsBarHidden()) return;
            POINT devCursor;
            if (!GetCursorPos(out devCursor)) return;
            var cursor = GetFromDeviceMatrix().Transform(new WpfPoint(devCursor.X, devCursor.Y));
            double revealX = window.ActualWidth > 0 ? window.Left + window.ActualWidth / 2 : anchorX;
            bool inTopZone = Math.Abs(cursor.X - revealX) <= 180 &&
                             cursor.Y >= anchorArea.Top - 2 && cursor.Y <= anchorArea.Top + 10;

            if (inTopZone || IsBusyOrInteracting()) {
                if (autoHidden) SetAutoHidden(false);
                return;
            }
            if (!autoHidden && (DateTime.UtcNow - autoHideLeaveAt).TotalMilliseconds >= 550) {
                SetAutoHidden(true);
            }
        }

        void Drag(object sender, MouseButtonEventArgs e) {
            if (e.Handled || e.LeftButton != MouseButtonState.Pressed) return;
            if (autoHidden) SetAutoHidden(false);
            WpfPoint before = new WpfPoint(window.Left, window.Top);
            window.DragMove();
            if ((new WpfPoint(window.Left, window.Top) - before).Length < 3) {
                if (compactCollapsed) {
                    SetCompactCollapsed(false);
                    inputHost.UpdateLayout();
                }
                input.Focus();
                UpdateVisualState();
                return;
            }
            anchorArea = CurrentMonitorWorkAreaDip();
            anchorH = AnchorH.Center;
            anchorV = AnchorV.Top;
            anchorX = window.Left + window.ActualWidth / 2;
            anchorY = prefs.displayMode == "autohide" ? anchorArea.Top : window.Top;
            if (prefs.displayMode == "autohide") Place();
        }

        static void Animate(FrameworkElement part, DependencyProperty property, double value) {
            var a = new DoubleAnimation(value, TimeSpan.FromMilliseconds(135)) {
                EasingFunction = new CubicEase { EasingMode = EasingMode.EaseOut }
            };
            part.BeginAnimation(property, a);
        }

        void Hover(bool over) {
            close.IsHitTestVisible = over && !compactCollapsed && !autoHidden;
            Animate(close, UIElement.OpacityProperty, over && !compactCollapsed && !autoHidden ? 1 : 0);
        }

        void SetCompactCollapsed(bool collapse) {
            if (compactCollapsed == collapse) return;
            compactCollapsed = collapse;
            inputHost.Visibility = collapse ? Visibility.Collapsed : Visibility.Visible;
            pillInner.Margin = collapse ? new Thickness(12, 7, 12, 7) : new Thickness(16, 7, 9, 7);
            if (collapse) {
                close.IsHitTestVisible = false;
                Animate(close, UIElement.OpacityProperty, 0);
            }
        }

        void UpdateVisualState() {
            bool editing = window.IsActive && input.IsKeyboardFocused;
            bool focusPending = DateTime.UtcNow < focusHoldUntil;
            bool active = working || listening || editing || focusPending || hovering || menuOpen || input.Text.Length > 0;
            bool wantCompact = !autoHidden && prefs.displayMode == "compact" && !active && chip.Visibility != Visibility.Visible;
            SetCompactCollapsed(wantCompact);

            double width = autoHidden
                ? AutoHideLipWidth
                : (wantCompact
                    ? CompactWidth
                    : (editing || focusPending || (menuOpen && menuOpenedExpanded) || input.Text.Length > 0 ? EditingWidth : StandardWidth));
            Animate(pill, FrameworkElement.WidthProperty, width);
            Animate(ring, UIElement.OpacityProperty, editing ? 1 : 0);

            double targetOpacity = active || chip.Visibility == Visibility.Visible
                ? 1.0
                : (autoHidden ? Math.Max(0.35, prefs.IdleOpacity()) : prefs.IdleOpacity());
            // Hard lower bound 0.20 (80% max transparency) so bar is always recoverable.
            if (targetOpacity < 0.20) targetOpacity = 0.20;
            Animate(window, UIElement.OpacityProperty, targetOpacity);
        }

        void RecordHistory(string text) {
            commandHistory.Remove(text);
            commandHistory.Add(text);
            while (commandHistory.Count > MaxHistory) commandHistory.RemoveAt(0);
            historyIndex = -1;
        }

        void KeyDown(object sender, KeyEventArgs e) {
            if (e.Key == Key.OemComma && Keyboard.Modifiers == ModifierKeys.Control) {
                e.Handled = true;
                OpenSettingsMenu();
            } else if (e.Key == Key.Escape) {
                e.Handled = true;
                if (working || listening) Stop();
                else { Chip(""); GiveBack(); }
            } else if (e.Key == Key.Enter && input.IsKeyboardFocused &&
                       (Keyboard.Modifiers & ModifierKeys.Shift) == 0) {
                e.Handled = true;
                if (!e.IsRepeat && Say(input.Text)) input.Clear();
            } else if ((e.Key == Key.Up || e.Key == Key.Down) && input.IsKeyboardFocused &&
                       commandHistory.Count > 0 && !input.Text.Contains("\n")) {
                e.Handled = true;
                if (e.Key == Key.Up) {
                    if (historyIndex < 0) historyIndex = commandHistory.Count - 1;
                    else if (historyIndex > 0) historyIndex--;
                    input.Text = commandHistory[historyIndex];
                    input.CaretIndex = input.Text.Length;
                } else {
                    if (historyIndex < 0) return;
                    if (historyIndex < commandHistory.Count - 1) {
                        historyIndex++;
                        input.Text = commandHistory[historyIndex];
                        input.CaretIndex = input.Text.Length;
                    } else {
                        historyIndex = -1;
                        input.Clear();
                    }
                }
            }
        }

        bool Say(string text) {
            text = text.Trim();
            if (text.Length == 0 || failed) return false;
            if (!localMode && string.IsNullOrWhiteSpace(activeRelay) && string.IsNullOrWhiteSpace(connCfg.relay)) {
                Chip(T("릴레이 서버가 설정되지 않음 — 연결 설정 창을 엽니다.", "No relay server configured — opening Connection settings."), "error", 5);
                OpenRelayDialog();
                return false;
            }
            if (!GiveBack()) {
                Chip(T("제어할 앱을 먼저 선택한 뒤 다시 시도함.", "Select the app you want to control, then try again."), "error");
                return false;
            }
            RecordHistory(text);
            paused = false;
            working = true;
            State();
            Chip(loading ? startup + "\n" + text : text);
            Send(new {
                kind = "say",
                text,
                serial = ++serial,
                screen,
                auto_screen = prefs.autoFollowMonitor,
                target_hwnd = previous.ToInt64(),
                save = saveScreenshots,
                action_delay_ms = prefs.actionDelayMs,
                typing_ms = prefs.typingMs,
                timeout = prefs.timeoutSec,
                capture_size = prefs.captureSize
            });
            return true;
        }
        void Stop() {
            SetInputMonitor(false);
            speech.Off();
            Send(new { kind = "stop", serial = ++serial });
            marks.Clear();
            Chip(T("중지됨", "Stopped"), "", 3);
        }
        void Pause(string note = null) {
            SetInputMonitor(false);
            paused = true;
            working = false;
            pauseReason = note;
            speech.Off();
            Send(new { kind = "pause", serial = ++serial });
            marks.Clear();
            State();
            Chip(note ?? T("일시정지됨", "Paused"), "", 3);
            GiveBack();
        }
        void State() {
            stop.Visibility = working ? Visibility.Visible : Visibility.Collapsed;
            if (!working) PassClick(false);
            SetInputMonitor(working);
            SyncMenuChecks();
            UpdateVisualState();
        }
        void VoiceState(bool on, string problem) {
            listening = on;
            mic.ToolTip = on ? T("음성 중지", "Stop listening") : T("음성 입력", "Talk");
            AutomationProperties.SetName(mic, (string)mic.ToolTip);
            microphone.Fill = on ? MediaBrushes.White : MediaBrushes.Transparent;
            Part<FrameworkElement>("Level").Visibility = on ? Visibility.Visible : Visibility.Collapsed;
            if (problem != null) Chip(problem, "error", 8);
            else if (!working) {
                string hintMsg = speech.IsRemoteActive
                    ? T("녹음 중… (마이크 재클릭 시 전송)", "Recording… (click mic to send)")
                    : T("듣는 중…", "Listening…");
                Chip(on ? hintMsg : "", "", 3);
            }
            SyncMenuChecks();
            UpdateVisualState();
        }
        void Chip(string text, string mode = "", int seconds = 0) {
            fade.Stop();
            if (String.IsNullOrWhiteSpace(text)) {
                chip.Visibility = Visibility.Collapsed;
                message.Clear();
                UpdateVisualState();
                return;
            }
            bool bad = mode == "error", result = bad || mode == "result";
            message.Text = text;
            message.MaxLines = result ? 14 : 4;
            message.MaxWidth = result ? 330 : 350;
            message.FontSize = result ? 13 : 12;
            message.Foreground = bad ? MediaBrushes.PeachPuff : MediaBrushes.WhiteSmoke;
            message.IsHitTestVisible = result;
            message.TextAlignment = result ? TextAlignment.Left : TextAlignment.Center;
            message.ScrollToHome();
            dismiss.Visibility = resultIcon.Visibility = result ? Visibility.Visible : Visibility.Collapsed;
            if (result) {
                resultIcon.Data = Geometry.Parse(bad
                    ? "F0 M8,0 A8,8 0 1 1 7.99,0 Z M7,3 L9,3 L9,9 L7,9 Z M7,11 L9,11 L9,13 L7,13 Z"
                    : "F0 M8,0 A8,8 0 1 1 7.99,0 Z M3,8 L4.4,6.6 L7,9.2 L11.7,4.5 L13,5.9 L7,12 Z");
                resultIcon.Fill = bad ? MediaBrushes.Orange : MediaBrushes.LightGreen;
            }
            chip.Visibility = Visibility.Visible;
            if (seconds != 0) { fade.Interval = TimeSpan.FromSeconds(seconds); fade.Start(); }
            UpdateVisualState();
        }

        void Screens(IList names, int selected) {
            screen = selected;
            screenNames.Clear();
            for (int i = 0; i < names.Count; i++) screenNames.Add(names[i].ToString());
            PopulateScreensMenu();
            SyncMenuChecks();
        }

        void Update(Dictionary<string, object> d) {
            string kind = (string)d["kind"];
            if (d.ContainsKey("serial") && (int)d["serial"] < serial) return;
            string text = d.ContainsKey("text") ? (string)d["text"] : "";
            switch (kind) {
                case "init":
                    activeRelay = d.ContainsKey("relay") && d["relay"] != null ? d["relay"].ToString() : "";
                    launcherPath = d.ContainsKey("launcher") && d["launcher"] != null ? d["launcher"].ToString() : "";
                    envHasKey = d.ContainsKey("has_key") && d["has_key"] is bool && (bool)d["has_key"];
                    localMode = d.ContainsKey("local_mode") && d["local_mode"] is bool && (bool)d["local_mode"];
                    SyncMenuChecks();
                    if (!localMode && string.IsNullOrWhiteSpace(activeRelay) && string.IsNullOrWhiteSpace(connCfg.relay)) {
                        RestoreFromTray(focus: false);
                        Chip(T("릴레이 미설정 — 바 우클릭(또는 Ctrl+,) → 연결 설정에서 서버 주소를 입력함", "Relay not set — right-click the bar (or Ctrl+,) → Connection"), "error", 0);
                    }
                    break;
                case "screens": Screens((IList)d["screens"], (int)d["selected"]); break;
                case "screen_selected":
                    if (d.ContainsKey("selected")) { screen = (int)d["selected"]; SyncMenuChecks(); }
                    break;
                case "loading":
                    loading = true;
                    startup = text;
                    if (!working && !listening) Chip(text);
                    break;
                case "ready":
                    loading = false;
                    if (!working && !listening) Chip("");
                    break;
                case "external_task":
                    if (d.ContainsKey("serial")) serial = Math.Max(serial, (int)d["serial"]);
                    paused = false;
                    working = true;
                    GiveBack();
                    State();
                    Chip(T("에이전트 작업: ", "Agent task: ") + text);
                    break;
                case "control_info":
                    controlEnabled = d.ContainsKey("enabled") && d["enabled"] is bool && (bool)d["enabled"];
                    controlRunning = d.ContainsKey("running") && d["running"] is bool && (bool)d["running"];
                    controlBind = d.ContainsKey("bind") && d["bind"] != null ? d["bind"].ToString() : "127.0.0.1";
                    controlPort = d.ContainsKey("port") ? Convert.ToInt32(d["port"]) : 9010;
                    controlUrl = d.ContainsKey("url") && d["url"] != null ? d["url"].ToString() : "";
                    controlToken = d.ContainsKey("token") && d["token"] != null ? d["token"].ToString() : "";
                    controlError = d.ContainsKey("error") && d["error"] != null ? d["error"].ToString() : "";
                    hermesInstalled = d.ContainsKey("hermes_installed") && d["hermes_installed"] is bool && (bool)d["hermes_installed"];
                    hubConnected = d.ContainsKey("hub_connected") && d["hub_connected"] is bool && (bool)d["hub_connected"];
                    hubEndpoint = d.ContainsKey("hub_endpoint") && d["hub_endpoint"] != null ? d["hub_endpoint"].ToString() : "";
                    hubError = d.ContainsKey("hub_error") && d["hub_error"] != null ? d["hub_error"].ToString() : "";
                    deviceName = d.ContainsKey("device_name") && d["device_name"] != null ? d["device_name"].ToString() : "";
                    SyncMenuChecks();
                    break;
                case "hermes_install_result":
                    {
                        bool ok = d.ContainsKey("ok") && d["ok"] is bool && (bool)d["ok"];
                        string target = d.ContainsKey("target") && d["target"] != null ? d["target"].ToString() : "";
                        string msg = ok
                            ? T("헤르메스 플러그인 설치 완료: ", "Hermes plugin installed: ") + target
                            : (d.ContainsKey("message") && d["message"] != null ? d["message"].ToString() : T("헤르메스 플러그인 설치 실패", "Hermes plugin install failed"));
                        Chip(msg, ok ? "result" : "error", 8);
                    }
                    break;
                case "working":
                    Chip(text);
                    break;
                case "draw":
                    if (prefs.showMarks) marks.Draw(d);
                    break;
                case "report":
                    reportReady = true;
                    if (reportItem != null) reportItem.IsEnabled = true;
                    break;
                case "failure":
                    failed = true;
                    paused = true;
                    loading = false;
                    input.IsReadOnly = true;
                    mic.IsEnabled = false;
                    goto case "error";
                case "error":
                    speech.Off();
                    working = false;
                    State();
                    {
                        string errCode = d.ContainsKey("code") && d["code"] != null ? d["code"].ToString() : "";
                        string shownErr = errCode == "no_relay"
                            ? T("릴레이 서버가 설정되지 않음 — 바 우클릭(또는 Ctrl+,) → 연결 설정에서 서버 주소를 입력함.", "No relay server configured — right-click the bar (or Ctrl+,) → Connection.")
                            : text;
                        Chip(shownErr, "error", failed ? 0 : prefs.resultDurationSec);
                        if (prefs.soundOnDone) SystemSounds.Exclamation.Play();
                        if ((inTray || minimizedToTaskbar) && prefs.trayNotifications && trayIcon != null && !string.IsNullOrWhiteSpace(shownErr))
                            trayIcon.ShowBalloonTip(4000, "FlashCUA Error", shownErr, Forms.ToolTipIcon.Error);
                    }
                    break;
                case "stopped":
                    speech.Off();
                    working = false;
                    marks.Clear();
                    State();
                    {
                        string msg = paused ? (pauseReason ?? T("일시정지됨", "Paused")) : T("중지됨", "Stopped");
                        pauseReason = null;
                        Chip(msg, "", 3);
                    }
                    break;
                case "result":
                    working = false;
                    State();
                    Chip(text, "result", prefs.resultDurationSec);
                    if (prefs.soundOnDone) SystemSounds.Asterisk.Play();
                    if ((inTray || minimizedToTaskbar) && prefs.trayNotifications && trayIcon != null && !string.IsNullOrWhiteSpace(text))
                        trayIcon.ShowBalloonTip(4000, "FlashCUA", text, Forms.ToolTipIcon.Info);
                    break;
            }
        }
    }
}
