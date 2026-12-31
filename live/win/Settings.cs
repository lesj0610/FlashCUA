using System;
using System.Collections.Generic;
using System.Globalization;
using System.IO;
using System.Net;
using System.Net.NetworkInformation;
using System.Net.Sockets;
using System.Runtime.InteropServices;
using System.Text;
using System.Threading.Tasks;
using System.Web.Script.Serialization;
using System.Windows;
using System.Windows.Controls;
using System.Windows.Media;
using Microsoft.Win32;

namespace FlashCUA {
    internal sealed class PanelSettings {
        public string displayMode = "standard";      // "standard" | "compact" | "autohide"
        public int transparencyPercent = 0;          // 0..80 (hard clamped so bar is never invisible)
        public string dockPosition = "top_center";   // "top_center" | "top_left" | "top_right" | "bottom_center"
        public bool showTrayIcon = true;
        public bool minimizeToTrayOnClose = false;
        public bool showInTaskbar = true;
        public bool alwaysOnTop = true;
        public bool startMinimizedToTray = false;
        public string hotkeyPreset = "ctrl_shift_space"; // "ctrl_shift_space" | "alt_shift_space" | "ctrl_alt_space" | "off"
        public bool globalHotkey = true;             // legacy compatibility flag
        public int resultDurationSec = 20;           // 5 | 10 | 20 | 0 (stay)
        public int actionDelayMs = 0;                // 0 (fast) | 120 (normal) | 350 (slow)
        public int typingMs = 1;                     // 1 (fast) | 15 (normal) | 40 (slow)
        public int timeoutSec = 300;                 // 60 | 180 | 300 | 600
        public string captureSize = "";              // "" (auto aspect-preserving) | "fast" | "balanced" | "high" | "ultra" | legacy "1280x736"/"1536x864"/"1920x1088"
        public bool autoPauseOnInput = true;         // pause immediately on physical mouse/keyboard input
        public bool showMarks = true;                // show click/arrow overlay annotations
        public bool soundOnDone = false;             // play subtle system chime on result/error
        public bool trayNotifications = true;        // show tray balloon when minimized
        public bool autoFollowMonitor = true;        // automatically target active window's monitor
        public string voiceEngine = "windows";       // "windows" | "remote"
        public bool voiceAutoSend = false;           // false = fill input box first (review before send)
        public string language = "auto";             // "auto" | "ko" | "en"

        public void Clamp() {
            if (displayMode != "standard" && displayMode != "compact" && displayMode != "autohide")
                displayMode = "standard";
            if (transparencyPercent < 0) transparencyPercent = 0;
            if (transparencyPercent > 80) transparencyPercent = 80;
            if (dockPosition != "top_center" && dockPosition != "top_left" &&
                dockPosition != "top_right" && dockPosition != "bottom_center")
                dockPosition = "top_center";
            if (displayMode == "autohide" && dockPosition == "bottom_center")
                dockPosition = "top_center";
            if (hotkeyPreset != "ctrl_shift_space" && hotkeyPreset != "alt_shift_space" &&
                hotkeyPreset != "ctrl_alt_space" && hotkeyPreset != "off")
                hotkeyPreset = globalHotkey ? "ctrl_shift_space" : "off";
            globalHotkey = hotkeyPreset != "off";
            if (resultDurationSec != 0 && resultDurationSec != 5 &&
                resultDurationSec != 10 && resultDurationSec != 20)
                resultDurationSec = 20;
            if (actionDelayMs != 0 && actionDelayMs != 120 && actionDelayMs != 350)
                actionDelayMs = 0;
            if (typingMs != 1 && typingMs != 15 && typingMs != 40)
                typingMs = 1;
            if (timeoutSec != 60 && timeoutSec != 180 && timeoutSec != 300 && timeoutSec != 600)
                timeoutSec = 300;
            if (captureSize == "auto") captureSize = "";
            else if (captureSize == "1280x736") captureSize = "fast";
            else if (captureSize == "1536x864") captureSize = "balanced";
            else if (captureSize == "1920x1088") captureSize = "high";
            if (captureSize != "" && captureSize != "fast" &&
                captureSize != "balanced" && captureSize != "high" && captureSize != "ultra")
                captureSize = "";
            if (voiceEngine != "windows" && voiceEngine != "remote")
                voiceEngine = "windows";
            if (language != "auto" && language != "ko" && language != "en")
                language = "auto";
        }

        public double IdleOpacity() {
            Clamp();
            return (100 - transparencyPercent) / 100.0;
        }

        public bool IsKorean() {
            if (language == "ko") return true;
            if (language == "en") return false;
            return CultureInfo.CurrentUICulture.TwoLetterISOLanguageName.Equals("ko", StringComparison.OrdinalIgnoreCase);
        }
    }

    internal sealed class ConnectionConfig {
        public string relay = "";
        public string key_dpapi = "";
        public string device_name = "";
        public string hub = "";
        public string stt_url = "";
        public string stt_model = "cohere-transcribe-2.0";
        public string stt_lang = "ko";
        public string stt_key_dpapi = "";
    }

    internal sealed class ControlDialogResult {
        public bool saved;
        public bool enabled;
        public string bind;
        public int port;
        public bool rotateToken;
    }

    internal static class Dpapi {
        [StructLayout(LayoutKind.Sequential)]
        struct DATA_BLOB {
            public uint cbData;
            public IntPtr pbData;
        }

        const uint CryptProtectUiForbidden = 0x01;

        [DllImport("crypt32.dll", SetLastError = true, CharSet = CharSet.Unicode)]
        static extern bool CryptProtectData(
            ref DATA_BLOB dataIn, string description, IntPtr entropy,
            IntPtr reserved, IntPtr prompt, uint flags, out DATA_BLOB dataOut);

        [DllImport("crypt32.dll", SetLastError = true, CharSet = CharSet.Unicode)]
        static extern bool CryptUnprotectData(
            ref DATA_BLOB dataIn, IntPtr description, IntPtr entropy,
            IntPtr reserved, IntPtr prompt, uint flags, out DATA_BLOB dataOut);

        [DllImport("kernel32.dll", SetLastError = true)]
        static extern IntPtr LocalFree(IntPtr hMem);

        public static string Protect(string plain) {
            if (string.IsNullOrEmpty(plain)) return "";
            byte[] raw = Encoding.UTF8.GetBytes(plain);
            DATA_BLOB inBlob = new DATA_BLOB { cbData = (uint)raw.Length, pbData = Marshal.AllocHGlobal(raw.Length) };
            DATA_BLOB outBlob = new DATA_BLOB();
            try {
                Marshal.Copy(raw, 0, inBlob.pbData, raw.Length);
                if (!CryptProtectData(ref inBlob, null, IntPtr.Zero, IntPtr.Zero, IntPtr.Zero, CryptProtectUiForbidden, out outBlob))
                    return "";
                byte[] cipher = new byte[outBlob.cbData];
                Marshal.Copy(outBlob.pbData, cipher, 0, cipher.Length);
                return Convert.ToBase64String(cipher);
            } finally {
                if (inBlob.pbData != IntPtr.Zero) Marshal.FreeHGlobal(inBlob.pbData);
                if (outBlob.pbData != IntPtr.Zero) LocalFree(outBlob.pbData);
            }
        }

        public static string Unprotect(string b64) {
            if (string.IsNullOrWhiteSpace(b64)) return "";
            byte[] cipher;
            try { cipher = Convert.FromBase64String(b64.Trim()); }
            catch { return ""; }
            if (cipher.Length == 0) return "";
            DATA_BLOB inBlob = new DATA_BLOB { cbData = (uint)cipher.Length, pbData = Marshal.AllocHGlobal(cipher.Length) };
            DATA_BLOB outBlob = new DATA_BLOB();
            try {
                Marshal.Copy(cipher, 0, inBlob.pbData, cipher.Length);
                if (!CryptUnprotectData(ref inBlob, IntPtr.Zero, IntPtr.Zero, IntPtr.Zero, IntPtr.Zero, CryptProtectUiForbidden, out outBlob))
                    return "";
                byte[] plain = new byte[outBlob.cbData];
                Marshal.Copy(outBlob.pbData, plain, 0, plain.Length);
                return Encoding.UTF8.GetString(plain);
            } finally {
                if (inBlob.pbData != IntPtr.Zero) Marshal.FreeHGlobal(inBlob.pbData);
                if (outBlob.pbData != IntPtr.Zero) LocalFree(outBlob.pbData);
            }
        }
    }

    internal static class ConfigStore {
        static readonly JavaScriptSerializer Json = new JavaScriptSerializer();

        public static string Dir() {
            string appData = Environment.GetFolderPath(Environment.SpecialFolder.ApplicationData);
            if (string.IsNullOrEmpty(appData)) appData = AppDomain.CurrentDomain.BaseDirectory;
            return Path.Combine(appData, "FlashCUA");
        }

        public static string PanelPath() { return Path.Combine(Dir(), "panel.json"); }
        public static string ConnectionPath() { return Path.Combine(Dir(), "connection.json"); }

        public static void WriteAtomic(string path, object payload) {
            string tmp = null;
            try {
                string dir = Path.GetDirectoryName(path);
                if (!string.IsNullOrEmpty(dir)) Directory.CreateDirectory(dir);
                tmp = path + ".tmp";
                File.WriteAllText(tmp, Json.Serialize(payload), new UTF8Encoding(false));
                if (File.Exists(path)) File.Replace(tmp, path, null);
                else File.Move(tmp, path);
            } catch {
                try { if (!string.IsNullOrEmpty(tmp) && File.Exists(tmp)) File.Delete(tmp); }
                catch { }
            }
        }

        public static PanelSettings LoadPanel() {
            try {
                string path = PanelPath();
                if (File.Exists(path)) {
                    var loaded = Json.Deserialize<PanelSettings>(File.ReadAllText(path, Encoding.UTF8));
                    if (loaded != null) { loaded.Clamp(); return loaded; }
                }
            } catch { }
            return new PanelSettings();
        }

        public static void SavePanel(PanelSettings prefs) {
            prefs.Clamp();
            WriteAtomic(PanelPath(), prefs);
        }

        public static ConnectionConfig LoadConnection() {
            try {
                string path = ConnectionPath();
                if (File.Exists(path)) {
                    var loaded = Json.Deserialize<ConnectionConfig>(File.ReadAllText(path, Encoding.UTF8));
                    if (loaded != null) return loaded;
                }
            } catch { }
            return new ConnectionConfig();
        }

        public static void SaveConnection(ConnectionConfig cfg) {
            WriteAtomic(ConnectionPath(), cfg);
        }
    }

    internal static class StartupReg {
        const string RunKey = @"Software\Microsoft\Windows\CurrentVersion\Run";
        const string ValueName = "FlashCUA";

        public static bool IsEnabled() {
            try {
                using (var key = Registry.CurrentUser.OpenSubKey(RunKey, false)) {
                    if (key == null) return false;
                    object val = key.GetValue(ValueName);
                    return val is string && !string.IsNullOrWhiteSpace((string)val);
                }
            } catch { return false; }
        }

        public static bool SetEnabled(bool enable, string launcherPath) {
            try {
                using (var key = Registry.CurrentUser.OpenSubKey(RunKey, true)) {
                    if (key == null) return false;
                    if (!enable) {
                        key.DeleteValue(ValueName, false);
                        return true;
                    }
                    if (string.IsNullOrWhiteSpace(launcherPath) || !File.Exists(launcherPath))
                        return false;
                    key.SetValue(ValueName, "\"" + launcherPath + "\"", RegistryValueKind.String);
                    return true;
                }
            } catch { return false; }
        }
    }

    internal static class L10n {
        public static string T(bool ko, string korean, string english) {
            return ko ? korean : english;
        }
    }

    internal static class SettingsDialogs {
        static Window MakeDialog(Window owner, string title, double width) {
            var dlg = new Window {
                Title = title,
                WindowStartupLocation = WindowStartupLocation.CenterScreen,
                ResizeMode = ResizeMode.NoResize,
                SizeToContent = SizeToContent.Height,
                Width = width,
                Topmost = true,
                Background = new SolidColorBrush(Color.FromRgb(28, 30, 36)),
                Foreground = new SolidColorBrush(Color.FromRgb(244, 246, 251)),
                FontFamily = new FontFamily("Segoe UI"),
                FontSize = 13
            };
            if (owner != null && owner.IsVisible) dlg.Owner = owner;
            return dlg;
        }

        static TextBlock Label(string text) {
            return new TextBlock {
                Text = text,
                Foreground = new SolidColorBrush(Color.FromRgb(200, 206, 218)),
                Margin = new Thickness(0, 8, 0, 4)
            };
        }

        static TextBox InputBox(string initial) {
            return new TextBox {
                Text = initial ?? "",
                Background = new SolidColorBrush(Color.FromRgb(40, 43, 52)),
                Foreground = Brushes.White,
                CaretBrush = Brushes.White,
                BorderBrush = new SolidColorBrush(Color.FromRgb(76, 82, 98)),
                Padding = new Thickness(8, 6, 8, 6)
            };
        }

        static PasswordBox SecretBox() {
            return new PasswordBox {
                Background = new SolidColorBrush(Color.FromRgb(40, 43, 52)),
                Foreground = Brushes.White,
                CaretBrush = Brushes.White,
                BorderBrush = new SolidColorBrush(Color.FromRgb(76, 82, 98)),
                Padding = new Thickness(8, 6, 8, 6)
            };
        }

        static Button ActionBtn(string text, bool primary) {
            return new Button {
                Content = text,
                MinWidth = 84,
                Padding = new Thickness(12, 6, 12, 6),
                Margin = new Thickness(8, 0, 0, 0),
                Background = primary
                    ? new SolidColorBrush(Color.FromRgb(42, 118, 224))
                    : new SolidColorBrush(Color.FromRgb(56, 60, 72)),
                Foreground = Brushes.White,
                BorderThickness = new Thickness(0),
                Cursor = System.Windows.Input.Cursors.Hand
            };
        }

        public static bool SameOrigin(string urlA, string urlB) {
            if (string.IsNullOrWhiteSpace(urlA) || string.IsNullOrWhiteSpace(urlB)) return false;
            Uri a, b;
            if (!Uri.TryCreate(urlA.Trim(), UriKind.Absolute, out a)) return false;
            if (!Uri.TryCreate(urlB.Trim(), UriKind.Absolute, out b)) return false;
            return string.Equals(a.Scheme, b.Scheme, StringComparison.OrdinalIgnoreCase) &&
                   string.Equals(a.Host, b.Host, StringComparison.OrdinalIgnoreCase) &&
                   a.Port == b.Port;
        }

        public static bool ShowRelayDialog(Window owner, bool ko, ConnectionConfig cfg, string activeRelay, bool envHasKey) {
            var dlg = MakeDialog(owner, L10n.T(ko, "FlashCUA 릴레이 연결 설정", "FlashCUA Relay Connection"), 420);
            var root = new StackPanel { Margin = new Thickness(18) };

            root.Children.Add(new TextBlock {
                Text = L10n.T(ko,
                    "릴레이 주소와 키를 저장하면 다음부터 PowerShell 없이 FlashCUA.exe 더블클릭만으로 바로 실행됨.",
                    "Save your relay address and key to launch FlashCUA.exe directly without PowerShell."),
                TextWrapping = TextWrapping.Wrap,
                Foreground = new SolidColorBrush(Color.FromRgb(168, 176, 192)),
                FontSize = 12,
                Margin = new Thickness(0, 0, 0, 6)
            });

            root.Children.Add(Label(L10n.T(ko, "릴레이 주소 (host:port)", "Relay address (host:port)")));
            string currentRelay = !string.IsNullOrWhiteSpace(cfg.relay) ? cfg.relay : (activeRelay ?? "");
            var relayBox = InputBox(currentRelay);
            root.Children.Add(relayBox);

            root.Children.Add(Label(L10n.T(
                ko,
                "이 PC 이름 / 별칭 (멀티 PC 구분용 — 비우면 " + Environment.MachineName + ")",
                "PC name / alias (for multi-PC hub — blank uses " + Environment.MachineName + ")")));
            var deviceNameBox = InputBox(cfg.device_name ?? "");
            root.Children.Add(deviceNameBox);

            bool hasSavedKey = !string.IsNullOrWhiteSpace(cfg.key_dpapi);
            string keyHint = hasSavedKey
                ? L10n.T(ko, "LIVE_KEY (DPAPI 암호화 저장됨 — 변경 시에만 입력)", "LIVE_KEY (saved with DPAPI — leave blank to keep)")
                : (envHasKey
                    ? L10n.T(ko, "LIVE_KEY (현재 환경변수 사용 중 — 영구 저장하려면 입력)", "LIVE_KEY (using env var — enter to save permanently)")
                    : L10n.T(ko, "LIVE_KEY (서버 /status 또는 /key 확인)", "LIVE_KEY (from relay server)"));
            root.Children.Add(Label(keyHint));
            var keyBox = SecretBox();
            root.Children.Add(keyBox);

            var clearKey = new CheckBox {
                Content = L10n.T(ko, "저장된 키 삭제", "Clear saved key"),
                Foreground = new SolidColorBrush(Color.FromRgb(210, 214, 224)),
                Margin = new Thickness(0, 8, 0, 0),
                Visibility = hasSavedKey ? Visibility.Visible : Visibility.Collapsed
            };
            root.Children.Add(clearKey);

            var errText = new TextBlock {
                Foreground = Brushes.PeachPuff,
                FontSize = 12,
                Margin = new Thickness(0, 8, 0, 0),
                TextWrapping = TextWrapping.Wrap,
                Visibility = Visibility.Collapsed
            };
            root.Children.Add(errText);

            var buttons = new StackPanel {
                Orientation = Orientation.Horizontal,
                HorizontalAlignment = HorizontalAlignment.Right,
                Margin = new Thickness(0, 14, 0, 0)
            };
            var cancelBtn = ActionBtn(L10n.T(ko, "취소", "Cancel"), false);
            var saveBtn = ActionBtn(L10n.T(ko, "저장 후 적용", "Save & Apply"), true);
            cancelBtn.IsCancel = true;
            saveBtn.IsDefault = true;

            bool saved = false;
            saveBtn.Click += delegate {
                string relay = relayBox.Text.Trim();
                if (relay.StartsWith("http://", StringComparison.OrdinalIgnoreCase)) relay = relay.Substring(7);
                else if (relay.StartsWith("https://", StringComparison.OrdinalIgnoreCase)) relay = relay.Substring(8);
                relay = relay.TrimEnd('/');
                if (relay.Length > 0 && !relay.Contains(":")) {
                    errText.Text = L10n.T(ko, "형식이 올바르지 않음: host:port 형태로 입력 필요 (예: 100.x.x.x:9000)", "Invalid format: enter host:port (e.g. 127.0.0.1:9000)");
                    errText.Visibility = Visibility.Visible;
                    return;
                }
                bool sameRelay = string.Equals((cfg.relay ?? "").Trim(), relay, StringComparison.OrdinalIgnoreCase);
                string nextKeyDpapi = cfg.key_dpapi;
                if (clearKey.IsChecked == true) {
                    nextKeyDpapi = "";
                } else if (!string.IsNullOrWhiteSpace(keyBox.Password)) {
                    nextKeyDpapi = Dpapi.Protect(keyBox.Password.Trim());
                    if (string.IsNullOrEmpty(nextKeyDpapi)) {
                        errText.Text = L10n.T(ko, "DPAPI 키 암호화 실패 — 저장되지 않음.", "Failed to encrypt key with DPAPI.");
                        errText.Visibility = Visibility.Visible;
                        return;
                    }
                } else if (!sameRelay) {
                    nextKeyDpapi = "";
                }
                cfg.relay = relay;
                cfg.device_name = deviceNameBox.Text.Trim();
                cfg.key_dpapi = nextKeyDpapi;
                ConfigStore.SaveConnection(cfg);
                saved = true;
                dlg.DialogResult = true;
            };
            cancelBtn.Click += delegate { dlg.Close(); };

            buttons.Children.Add(cancelBtn);
            buttons.Children.Add(saveBtn);
            root.Children.Add(buttons);
            dlg.Content = root;
            dlg.ShowDialog();
            return saved;
        }

        public static bool ShowSttDialog(Window owner, bool ko, ConnectionConfig cfg) {
            var dlg = MakeDialog(owner, L10n.T(ko, "원격 음성 인식 (OpenAI 호환 STT)", "Remote STT (OpenAI-compatible)"), 440);
            var root = new StackPanel { Margin = new Thickness(18) };

            root.Children.Add(new TextBlock {
                Text = L10n.T(ko,
                    "cohere-transcribe-2.0, Whisper 서버 등 /v1/audio/transcriptions 엔드포인트를 연결함.",
                    "Connect any OpenAI-compatible /v1/audio/transcriptions endpoint (e.g. Cohere Transcribe, Whisper)."),
                TextWrapping = TextWrapping.Wrap,
                Foreground = new SolidColorBrush(Color.FromRgb(168, 176, 192)),
                FontSize = 12,
                Margin = new Thickness(0, 0, 0, 6)
            });

            root.Children.Add(Label(L10n.T(ko, "STT 기본 URL (예: http://host:8092/v1)", "STT base URL (e.g. http://host:8092/v1)")));
            var urlBox = InputBox(cfg.stt_url);
            root.Children.Add(urlBox);

            root.Children.Add(Label(L10n.T(ko, "모델명", "Model name")));
            var modelBox = InputBox(string.IsNullOrWhiteSpace(cfg.stt_model) ? "cohere-transcribe-2.0" : cfg.stt_model);
            root.Children.Add(modelBox);

            root.Children.Add(Label(L10n.T(ko, "언어 코드 (ko / en / auto)", "Language code (ko / en / auto)")));
            var langBox = InputBox(string.IsNullOrWhiteSpace(cfg.stt_lang) ? "ko" : cfg.stt_lang);
            root.Children.Add(langBox);

            bool hasKey = !string.IsNullOrWhiteSpace(cfg.stt_key_dpapi);
            root.Children.Add(Label(hasKey
                ? L10n.T(ko, "API 키 (선택, DPAPI 저장됨 — 변경 시에만 입력)", "API key (optional, saved — leave blank to keep)")
                : L10n.T(ko, "API 키 (선택, 없으면 비워둠)", "API key (optional)")));
            var keyBox = SecretBox();
            root.Children.Add(keyBox);

            var clearSttKey = new CheckBox {
                Content = L10n.T(ko, "저장된 API 키 삭제", "Clear saved API key"),
                Foreground = new SolidColorBrush(Color.FromRgb(210, 214, 224)),
                Margin = new Thickness(0, 8, 0, 0),
                Visibility = hasKey ? Visibility.Visible : Visibility.Collapsed
            };
            root.Children.Add(clearSttKey);

            var statusText = new TextBlock {
                Foreground = new SolidColorBrush(Color.FromRgb(150, 224, 175)),
                FontSize = 12,
                Margin = new Thickness(0, 8, 0, 0),
                TextWrapping = TextWrapping.Wrap,
                Visibility = Visibility.Collapsed
            };
            root.Children.Add(statusText);

            var buttons = new StackPanel {
                Orientation = Orientation.Horizontal,
                HorizontalAlignment = HorizontalAlignment.Right,
                Margin = new Thickness(0, 14, 0, 0)
            };
            var testBtn = ActionBtn(L10n.T(ko, "연결 테스트", "Test"), false);
            var cancelBtn = ActionBtn(L10n.T(ko, "취소", "Cancel"), false);
            var saveBtn = ActionBtn(L10n.T(ko, "저장", "Save"), true);
            cancelBtn.IsCancel = true;
            saveBtn.IsDefault = true;

            testBtn.Click += async delegate {
                string u = urlBox.Text.Trim().TrimEnd('/');
                if (!u.StartsWith("http://", StringComparison.OrdinalIgnoreCase) &&
                    !u.StartsWith("https://", StringComparison.OrdinalIgnoreCase)) {
                    statusText.Foreground = Brushes.PeachPuff;
                    statusText.Text = L10n.T(ko, "http:// 또는 https:// URL을 입력해야 함.", "Enter an http:// or https:// URL.");
                    statusText.Visibility = Visibility.Visible;
                    return;
                }
                string probeUrl = u.EndsWith("/audio/transcriptions", StringComparison.OrdinalIgnoreCase)
                    ? u.Substring(0, u.Length - "/audio/transcriptions".Length) + "/models"
                    : u + "/models";
                string apiKey = "";
                if (!string.IsNullOrWhiteSpace(keyBox.Password)) {
                    apiKey = keyBox.Password.Trim();
                } else if (clearSttKey.IsChecked != true && SameOrigin(cfg.stt_url, u)) {
                    apiKey = Dpapi.Unprotect(cfg.stt_key_dpapi);
                }
                testBtn.IsEnabled = false;
                statusText.Foreground = Brushes.LightGray;
                statusText.Text = L10n.T(ko, "연결 확인 중…", "Testing connection…");
                statusText.Visibility = Visibility.Visible;
                string msg = await Task.Run(() => {
                    try {
                        var req = (HttpWebRequest)WebRequest.Create(probeUrl);
                        req.Method = "GET";
                        req.AllowAutoRedirect = false;
                        req.Timeout = 4000;
                        if (!string.IsNullOrEmpty(apiKey)) req.Headers["Authorization"] = "Bearer " + apiKey;
                        using (var resp = (HttpWebResponse)req.GetResponse())
                            return "OK: HTTP " + (int)resp.StatusCode;
                    } catch (WebException ex) {
                        var r = ex.Response as HttpWebResponse;
                        if (r != null) return "HTTP " + (int)r.StatusCode + " (" + r.StatusDescription + ")";
                        return "ERR: " + ex.Message;
                    } catch (Exception ex) {
                        return "ERR: " + ex.Message;
                    }
                });
                testBtn.IsEnabled = true;
                statusText.Foreground = msg.StartsWith("OK:") ? Brushes.LightGreen : Brushes.PeachPuff;
                statusText.Text = msg;
            };

            bool saved = false;
            saveBtn.Click += delegate {
                string u = urlBox.Text.Trim();
                if (u.Length > 0 && !u.StartsWith("http://", StringComparison.OrdinalIgnoreCase) &&
                    !u.StartsWith("https://", StringComparison.OrdinalIgnoreCase)) {
                    statusText.Foreground = Brushes.PeachPuff;
                    statusText.Text = L10n.T(ko, "URL은 http:// 또는 https://로 시작해야 함.", "URL must start with http:// or https://.");
                    statusText.Visibility = Visibility.Visible;
                    return;
                }
                bool sameOrigin = SameOrigin(cfg.stt_url, u);
                string nextKeyDpapi = cfg.stt_key_dpapi;
                if (clearSttKey.IsChecked == true) {
                    nextKeyDpapi = "";
                } else if (!string.IsNullOrWhiteSpace(keyBox.Password)) {
                    nextKeyDpapi = Dpapi.Protect(keyBox.Password.Trim());
                    if (string.IsNullOrEmpty(nextKeyDpapi)) {
                        statusText.Foreground = Brushes.PeachPuff;
                        statusText.Text = L10n.T(ko, "DPAPI 키 암호화 실패 — 저장되지 않음.", "Failed to encrypt API key with DPAPI.");
                        statusText.Visibility = Visibility.Visible;
                        return;
                    }
                } else if (!sameOrigin) {
                    // Never send a previously saved Bearer key to a different STT origin.
                    nextKeyDpapi = "";
                }
                cfg.stt_url = u;
                cfg.stt_model = modelBox.Text.Trim();
                cfg.stt_lang = langBox.Text.Trim();
                cfg.stt_key_dpapi = nextKeyDpapi;
                ConfigStore.SaveConnection(cfg);
                saved = true;
                dlg.DialogResult = true;
            };
            cancelBtn.Click += delegate { dlg.Close(); };

            buttons.Children.Add(testBtn);
            buttons.Children.Add(cancelBtn);
            buttons.Children.Add(saveBtn);
            root.Children.Add(buttons);
            dlg.Content = root;
            dlg.ShowDialog();
            return saved;
        }

        static bool IsAllowedPlaintextBind(IPAddress ip) {
            if (ip == null) return false;
            if (IPAddress.IsLoopback(ip)) return true;
            if (ip.Equals(IPAddress.Any) || ip.Equals(IPAddress.IPv6Any)) return false;
            byte[] b = ip.GetAddressBytes();
            if (ip.AddressFamily == AddressFamily.InterNetwork && b.Length == 4) {
                if (b[0] == 10) return true;                                  // 10.0.0.0/8 (RFC1918)
                if (b[0] == 172 && b[1] >= 16 && b[1] <= 31) return true;     // 172.16.0.0/12 (RFC1918)
                if (b[0] == 192 && b[1] == 168) return true;                  // 192.168.0.0/16 (RFC1918)
                if (b[0] == 100 && b[1] >= 64 && b[1] <= 127) return true;    // 100.64.0.0/10 (CGNAT/Tailscale/VPN)
                if (b[0] == 169 && b[1] == 254) return true;                  // 169.254.0.0/16 (link-local)
                return false;
            }
            if (ip.AddressFamily == AddressFamily.InterNetworkV6 && b.Length == 16) {
                if (ip.IsIPv6LinkLocal) return true;                          // fe80::/10
                if ((b[0] & 0xfe) == 0xfc) return true;                       // fc00::/7 (ULA private)
                return false;
            }
            return false;
        }

        static List<string> EnumerateBindCandidates() {
            var list = new List<string>();
            var seen = new HashSet<string>(StringComparer.OrdinalIgnoreCase);
            list.Add("127.0.0.1 (localhost)");
            seen.Add("127.0.0.1");
            try {
                foreach (NetworkInterface ni in NetworkInterface.GetAllNetworkInterfaces()) {
                    if (ni.OperationalStatus != OperationalStatus.Up) continue;
                    foreach (UnicastIPAddressInformation ua in ni.GetIPProperties().UnicastAddresses) {
                        if (ua.Address.AddressFamily != AddressFamily.InterNetwork) continue;
                        if (!IsAllowedPlaintextBind(ua.Address)) continue;
                        string ip = ua.Address.ToString();
                        if (seen.Contains(ip)) continue;
                        seen.Add(ip);
                        list.Add(ip + " (" + ni.Name + ")");
                    }
                }
            } catch { }
            return list;
        }

        static string ExtractBindIp(string raw) {
            if (string.IsNullOrWhiteSpace(raw)) return "127.0.0.1";
            string s = raw.Trim();
            int sp = s.IndexOf(' ');
            if (sp > 0) s = s.Substring(0, sp).Trim();
            return s;
        }

        public static ControlDialogResult ShowControlDialog(
            Window owner, bool ko, bool enabled, string bind, int port, string activeUrl, string token, string lastError,
            bool hubConnected = false, string hubEndpoint = "", string deviceName = "", string hubError = "") {
            var res = new ControlDialogResult {
                saved = false,
                enabled = enabled,
                bind = string.IsNullOrWhiteSpace(bind) ? "127.0.0.1" : bind,
                port = port > 0 ? port : 9010,
                rotateToken = false
            };

            var dlg = MakeDialog(owner, L10n.T(ko, "에이전트 연동 (제어 API / 멀티 PC 허브)", "Agent Integration (Control API / Multi-PC Hub)"), 480);
            var root = new StackPanel { Margin = new Thickness(18) };

            string shownDev = string.IsNullOrWhiteSpace(deviceName) ? Environment.MachineName : deviceName;
            string hubSummary;
            Brush hubBrush;
            if (hubConnected && !string.IsNullOrWhiteSpace(hubEndpoint)) {
                hubSummary = L10n.T(
                    ko,
                    "✓ 멀티 PC 역방향 허브 연결됨: " + shownDev + " → " + hubEndpoint + " (방화벽·포트 설정 불필요)",
                    "✓ Multi-PC reverse hub connected: " + shownDev + " → " + hubEndpoint + " (no inbound firewall/port needed)");
                hubBrush = Brushes.LightGreen;
            } else if (!string.IsNullOrWhiteSpace(hubEndpoint)) {
                hubSummary = L10n.T(
                    ko,
                    "멀티 PC 허브 대기 중 (" + shownDev + " → " + hubEndpoint + ")" + (string.IsNullOrWhiteSpace(hubError) ? "" : ": " + hubError),
                    "Multi-PC hub reconnecting (" + shownDev + " → " + hubEndpoint + ")" + (string.IsNullOrWhiteSpace(hubError) ? "" : ": " + hubError));
                hubBrush = Brushes.PeachPuff;
            } else {
                hubSummary = L10n.T(
                    ko,
                    "멀티 PC 허브: 릴레이 서버 연결 시 자동 등록됨 (PC 이름은 '연결 설정 → 릴레이 서버'에서 변경)",
                    "Multi-PC hub: auto-registers when relay is configured (rename PC in Connection -> Relay)");
                hubBrush = new SolidColorBrush(Color.FromRgb(168, 176, 192));
            }
            root.Children.Add(new TextBlock {
                Text = hubSummary,
                TextWrapping = TextWrapping.Wrap,
                Foreground = hubBrush,
                FontSize = 12,
                FontWeight = FontWeights.SemiBold,
                Margin = new Thickness(0, 0, 0, 8)
            });

            root.Children.Add(new TextBlock {
                Text = L10n.T(ko,
                    "같은 PC의 헤르메스는 127.0.0.1로 자동 연결됨. 원격 서버(Ubuntu) 헤르메스는 위 멀티 PC 역방향 허브를 통해 방화벽 없이 자동 연동됨.",
                    "Same-PC Hermes connects automatically on 127.0.0.1. A remote server Hermes connects automatically via the multi-PC reverse hub above with no inbound firewall rules."),
                TextWrapping = TextWrapping.Wrap,
                Foreground = new SolidColorBrush(Color.FromRgb(168, 176, 192)),
                FontSize = 12,
                Margin = new Thickness(0, 0, 0, 8)
            });

            var enableChk = new CheckBox {
                Content = L10n.T(ko, "에이전트 연동 활성화 (로컬 제어 API + 멀티 PC 역방향 허브)", "Enable Agent Integration (local Control API + multi-PC reverse hub)"),
                IsChecked = enabled,
                Foreground = Brushes.White,
                Margin = new Thickness(0, 2, 0, 6)
            };
            root.Children.Add(enableChk);

            root.Children.Add(Label(L10n.T(ko, "바인드 IP (목록 선택 또는 직접 입력)", "Bind IP (pick interface or type any IP)")));
            var bindCombo = new ComboBox {
                IsEditable = true,
                Background = Brushes.White,
                Foreground = Brushes.Black,
                Padding = new Thickness(6, 5, 6, 5)
            };
            var candidates = EnumerateBindCandidates();
            foreach (string c in candidates) bindCombo.Items.Add(c);
            bindCombo.Text = res.bind;
            root.Children.Add(bindCombo);

            root.Children.Add(Label(L10n.T(ko, "포트 (1~65535, 기본 9010)", "Port (1..65535, default 9010)")));
            var portBox = InputBox(res.port.ToString());
            root.Children.Add(portBox);

            string displayUrl = !string.IsNullOrWhiteSpace(activeUrl)
                ? activeUrl
                : ("http://" + res.bind + ":" + res.port);
            root.Children.Add(Label(L10n.T(ko, "현재 엔드포인트", "Active endpoint")));
            var urlView = InputBox(displayUrl);
            urlView.IsReadOnly = true;
            root.Children.Add(urlView);

            var copyRow = new StackPanel {
                Orientation = Orientation.Horizontal,
                Margin = new Thickness(0, 10, 0, 0)
            };
            var copyTokBtn = ActionBtn(L10n.T(ko, "토큰 복사", "Copy token"), false);
            copyTokBtn.Margin = new Thickness(0, 0, 8, 0);
            var copyCmdBtn = ActionBtn(L10n.T(ko, "원격 연결 명령 복사", "Copy remote CLI cmd"), false);
            copyCmdBtn.Margin = new Thickness(0);
            copyTokBtn.IsEnabled = !string.IsNullOrWhiteSpace(token);
            copyCmdBtn.IsEnabled = !string.IsNullOrWhiteSpace(token);
            copyRow.Children.Add(copyTokBtn);
            copyRow.Children.Add(copyCmdBtn);
            root.Children.Add(copyRow);

            var rotateChk = new CheckBox {
                Content = L10n.T(ko, "저장 시 Bearer 토큰 새로 발급 (기존 원격 클라이언트 재연결 필요)", "Rotate Bearer token on save"),
                Foreground = new SolidColorBrush(Color.FromRgb(210, 214, 224)),
                Margin = new Thickness(0, 10, 0, 0)
            };
            root.Children.Add(rotateChk);

            var infoText = new TextBlock {
                Foreground = string.IsNullOrWhiteSpace(lastError) ? Brushes.LightGreen : Brushes.PeachPuff,
                FontSize = 12,
                Margin = new Thickness(0, 8, 0, 0),
                TextWrapping = TextWrapping.Wrap,
                Text = lastError ?? "",
                Visibility = string.IsNullOrWhiteSpace(lastError) ? Visibility.Collapsed : Visibility.Visible
            };
            root.Children.Add(infoText);

            copyTokBtn.Click += delegate {
                try {
                    Clipboard.SetText(token ?? "");
                    infoText.Foreground = Brushes.LightGreen;
                    infoText.Text = L10n.T(ko, "Bearer 토큰이 클립보드에 복사됨.", "Bearer token copied to clipboard.");
                    infoText.Visibility = Visibility.Visible;
                } catch { }
            };
            copyCmdBtn.Click += delegate {
                try {
                    string b = ExtractBindIp(bindCombo.Text);
                    IPAddress parsedCopy;
                    if (!IPAddress.TryParse(b, out parsedCopy) || !IsAllowedPlaintextBind(parsedCopy)) {
                        infoText.Foreground = Brushes.PeachPuff;
                        infoText.Text = L10n.T(ko,
                            "공인 IP·와일드카드 평문 HTTP는 금지됨. 127.0.0.1 + HTTPS 프록시(https://<도메인>) 또는 사설 LAN/VPN IP를 선택함.",
                            "Plaintext HTTP on public/wildcard IP is blocked. Use a private LAN/VPN IP or bind 127.0.0.1 behind an https:// TLS proxy.");
                        infoText.Visibility = Visibility.Visible;
                        return;
                    }
                    string p = portBox.Text.Trim();
                    string host = parsedCopy.ToString();
                    string cliUrl = host.Contains(":") ? ("http://[" + host + "]:" + p) : ("http://" + host + ":" + p);
                    Clipboard.SetText("hermes flashcua connect " + cliUrl + " --token " + (token ?? ""));
                    infoText.Foreground = Brushes.LightGreen;
                    infoText.Text = L10n.T(ko, "원격 연결 명령이 클립보드에 복사됨.", "Remote connect command copied to clipboard.");
                    infoText.Visibility = Visibility.Visible;
                } catch { }
            };

            var buttons = new StackPanel {
                Orientation = Orientation.Horizontal,
                HorizontalAlignment = HorizontalAlignment.Right,
                Margin = new Thickness(0, 14, 0, 0)
            };
            var cancelBtn = ActionBtn(L10n.T(ko, "취소", "Cancel"), false);
            var saveBtn = ActionBtn(L10n.T(ko, "저장 후 적용", "Save & Apply"), true);
            cancelBtn.IsCancel = true;
            saveBtn.IsDefault = true;

            saveBtn.Click += delegate {
                string chosenIp = ExtractBindIp(bindCombo.Text);
                IPAddress parsedIp;
                if (!IPAddress.TryParse(chosenIp, out parsedIp)) {
                    infoText.Foreground = Brushes.PeachPuff;
                    infoText.Text = L10n.T(ko, "올바른 IP 주소를 입력해야 함 (예: 127.0.0.1, 사설 LAN/VPN IP).", "Enter a valid IP address (e.g. 127.0.0.1 or a private LAN/VPN IP).");
                    infoText.Visibility = Visibility.Visible;
                    return;
                }
                if (!IsAllowedPlaintextBind(parsedIp)) {
                    infoText.Foreground = Brushes.PeachPuff;
                    infoText.Text = L10n.T(ko,
                        "공인 IP 또는 0.0.0.0 평문 HTTP 바인드는 보안상 허용되지 않음. 사설 LAN/WireGuard/Tailscale IP를 쓰거나 127.0.0.1 바인드 + HTTPS 리버스 프록시를 사용함.",
                        "Plaintext HTTP bind on public IP or 0.0.0.0 is blocked. Use a private LAN/VPN IP, or bind 127.0.0.1 behind an HTTPS reverse proxy.");
                    infoText.Visibility = Visibility.Visible;
                    return;
                }
                if (enableChk.IsChecked == true && !IPAddress.IsLoopback(parsedIp)) {
                    var confirm = MessageBox.Show(
                        dlg,
                        L10n.T(ko,
                            "비루프백 주소(" + parsedIp.ToString() + ")로 평문 HTTP 제어 API를 바인드하려 함.\n\nBearer 토큰을 가진 원격 클라이언트가 데스크톱 전체를 제어할 수 있으므로 WireGuard·Tailscale 같은 암호화 VPN 또는 신뢰된 사설 LAN에서만 사용해야 함.\n\n계속 적용하시겠습니까?",
                            "You are binding the plaintext HTTP Control API to a non-loopback address (" + parsedIp.ToString() + ").\n\nAnyone holding the Bearer token on this network can control your desktop. Use only over an encrypted VPN (WireGuard/Tailscale) or trusted private LAN.\n\nContinue?"),
                        L10n.T(ko, "원격 제어 API 바인드 확인", "Confirm Remote Control API Bind"),
                        MessageBoxButton.OKCancel,
                        MessageBoxImage.Warning);
                    if (confirm != MessageBoxResult.OK) return;
                }
                int parsedPort;
                if (!int.TryParse(portBox.Text.Trim(), out parsedPort) || parsedPort < 1 || parsedPort > 65535) {
                    infoText.Foreground = Brushes.PeachPuff;
                    infoText.Text = L10n.T(ko, "포트는 1~65535 사이 숫자여야 함.", "Port must be between 1 and 65535.");
                    infoText.Visibility = Visibility.Visible;
                    return;
                }
                res.saved = true;
                res.enabled = enableChk.IsChecked == true;
                res.bind = parsedIp.ToString();
                res.port = parsedPort;
                res.rotateToken = rotateChk.IsChecked == true;
                dlg.DialogResult = true;
            };
            cancelBtn.Click += delegate { dlg.Close(); };

            buttons.Children.Add(cancelBtn);
            buttons.Children.Add(saveBtn);
            root.Children.Add(buttons);
            dlg.Content = root;
            dlg.ShowDialog();
            return res;
        }
    }
}
