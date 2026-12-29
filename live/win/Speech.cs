using System;
using System.Collections.Generic;
using System.IO;
using System.Net;
using System.Runtime.InteropServices;
using System.Speech.Recognition;
using System.Text;
using System.Threading;
using System.Threading.Tasks;
using System.Web.Script.Serialization;
using System.Windows.Threading;

namespace FlashCUA {
    // Supports both Windows local dictation (System.Speech) and OpenAI-compatible
    // remote STT (/v1/audio/transcriptions, e.g. Cohere Transcribe / Whisper) via winmm.dll.
    internal sealed class Speech {
        [StructLayout(LayoutKind.Sequential)]
        struct WAVEFORMATEX {
            public ushort wFormatTag;
            public ushort nChannels;
            public uint nSamplesPerSec;
            public uint nAvgBytesPerSec;
            public ushort nBlockAlign;
            public ushort wBitsPerSample;
            public ushort cbSize;
        }

        [StructLayout(LayoutKind.Sequential)]
        struct WAVEHDR {
            public IntPtr lpData;
            public uint dwBufferLength;
            public uint dwBytesRecorded;
            public IntPtr dwUser;
            public uint dwFlags;
            public uint dwLoops;
            public IntPtr lpNext;
            public IntPtr reserved;
        }

        const uint WaveMapper = 0xFFFFFFFF;
        const uint CallbackNull = 0x00000000;
        const uint WhdrDone = 0x00000001;
        const uint WhdrInQueue = 0x00000010;
        const int MmsysErrNoError = 0;
        const int SampleRate = 16000;
        const int MaxPcmBytes = SampleRate * 2 * 120; // 120 s safety cap (~3.8 MB)
        const int MaxSttResponseChars = 262144;

        [DllImport("winmm.dll")]
        static extern int waveInOpen(out IntPtr hWaveIn, uint uDeviceID, ref WAVEFORMATEX lpFormat,
            IntPtr dwCallback, IntPtr dwInstance, uint fdwOpen);
        [DllImport("winmm.dll")]
        static extern int waveInPrepareHeader(IntPtr hWaveIn, IntPtr lpWaveInHdr, int uSize);
        [DllImport("winmm.dll")]
        static extern int waveInUnprepareHeader(IntPtr hWaveIn, IntPtr lpWaveInHdr, int uSize);
        [DllImport("winmm.dll")]
        static extern int waveInAddBuffer(IntPtr hWaveIn, IntPtr lpWaveInHdr, int uSize);
        [DllImport("winmm.dll")]
        static extern int waveInStart(IntPtr hWaveIn);
        [DllImport("winmm.dll")]
        static extern int waveInStop(IntPtr hWaveIn);
        [DllImport("winmm.dll")]
        static extern int waveInReset(IntPtr hWaveIn);
        [DllImport("winmm.dll")]
        static extern int waveInClose(IntPtr hWaveIn);

        readonly Dispatcher ui;
        readonly Action<string> heard;
        readonly Action<bool, string> state;
        readonly Action<int> level;
        readonly Func<bool> isKorean;

        SpeechRecognitionEngine engine;
        ManualResetEventSlim stopRemote;
        bool remoteActive;
        int epoch;

        public Speech(Dispatcher ui, Action<string> heard, Action<bool, string> state, Action<int> level, Func<bool> isKorean = null) {
            this.ui = ui; this.heard = heard; this.state = state; this.level = level;
            this.isKorean = isKorean ?? (() => false);
        }

        string Msg(string ko, string en) { return isKorean() ? ko : en; }

        public bool IsRemoteActive { get { return remoteActive; } }

        internal static SpeechRecognitionEngine Dictation() {
            var speech = new SpeechRecognitionEngine();
            try {
                speech.LoadGrammar(new DictationGrammar());
                speech.EndSilenceTimeout = TimeSpan.FromMilliseconds(350);
                speech.EndSilenceTimeoutAmbiguous = TimeSpan.FromMilliseconds(650);
                return speech;
            } catch { speech.Dispose(); throw; }
        }

        public async void On() {
            int id = ++epoch;
            remoteActive = false;
            state(true, null);
            try {
                var s = await Task.Run(() => {
                    var e = Dictation();
                    try { e.SetInputToDefaultAudioDevice(); return e; }
                    catch { e.Dispose(); throw; }
                });
                if (epoch != id) { s.Dispose(); return; }
                engine = s;
                s.AudioLevelUpdated += (sender, args) => ui.BeginInvoke(new Action(() => {
                    if (epoch == id) level(args.AudioLevel);
                }));
                s.SpeechRecognized += (sender, args) => ui.BeginInvoke(new Action(() => {
                    if (epoch == id && args.Result.Confidence >= .5) heard(args.Result.Text);
                }));
                s.RecognizeCompleted += (sender, args) => ui.BeginInvoke(new Action(() => {
                    if (epoch == id) Off(Msg("마이크 인식이 중단됨. 마이크를 다시 클릭함.", "The microphone stopped. Click the mic to try again."));
                }));
                s.RecognizeAsync(RecognizeMode.Multiple);
            } catch (Exception e) {
                if (epoch == id) Off(Msg("마이크를 사용할 수 없음: " + e.Message + " (텍스트 입력 가능)", "Microphone unavailable. " + e.Message + " You can still type."));
            }
        }

        public void OnRemote(string baseUrl, string model, string lang, string apiKey, Action<string> statusHint) {
            if (string.IsNullOrWhiteSpace(baseUrl)) {
                Off(Msg("원격 STT URL이 미설정됨 — ⚙ → 음성 / STT에서 설정함.", "Remote STT URL is not configured. Open Settings -> Voice & STT."));
                return;
            }
            int id = ++epoch;
            var stopper = new ManualResetEventSlim(false);
            stopRemote = stopper;
            remoteActive = true;
            state(true, null);

            Task.Run(() => {
                byte[] pcm = null;
                string err = null;
                try {
                    pcm = RecordPcm(id, stopper);
                } catch (Exception ex) {
                    err = Msg("마이크 오류: ", "Microphone error: ") + ex.Message;
                } finally {
                    stopper.Dispose();
                }

                if (epoch != id) return;
                if (err != null) {
                    ui.BeginInvoke(new Action(() => { if (epoch == id) Off(err); }));
                    return;
                }
                if (pcm == null || pcm.Length < 1600) {
                    ui.BeginInvoke(new Action(() => { if (epoch == id) Off(null); }));
                    return;
                }

                ui.BeginInvoke(new Action(() => {
                    if (epoch == id) {
                        remoteActive = false;
                        state(false, null);
                        if (statusHint != null) statusHint(Msg("음성 변환 중…", "Transcribing…"));
                    }
                }));

                try {
                    string text = TranscribeRemote(baseUrl, model, lang, apiKey, WrapWav(pcm));
                    ui.BeginInvoke(new Action(() => {
                        if (epoch != id) return;
                        if (!string.IsNullOrWhiteSpace(text)) heard(text.Trim());
                        else if (statusHint != null) statusHint("");
                    }));
                } catch (Exception ex) {
                    ui.BeginInvoke(new Action(() => {
                        if (epoch == id) Off(Msg("STT 변환 실패: ", "STT failed: ") + ex.Message);
                    }));
                }
            });
        }

        public void FinishRemote() {
            var s = stopRemote;
            stopRemote = null;
            if (s != null) {
                try { s.Set(); }
                catch (ObjectDisposedException) { }
            }
        }

        public void Off(string problem = null) {
            ++epoch;
            remoteActive = false;
            var s = stopRemote;
            stopRemote = null;
            if (s != null) {
                try { s.Set(); }
                catch (ObjectDisposedException) { }
            }
            var old = engine;
            engine = null;
            state(false, problem);
            if (old != null) Task.Run(() => {
                try { old.RecognizeAsyncCancel(); }
                catch (InvalidOperationException) { }
                finally { old.Dispose(); }
            });
        }

        byte[] RecordPcm(int id, ManualResetEventSlim stopper) {
            var fmt = new WAVEFORMATEX {
                wFormatTag = 1,
                nChannels = 1,
                nSamplesPerSec = SampleRate,
                wBitsPerSample = 16,
                nBlockAlign = 2,
                nAvgBytesPerSec = SampleRate * 2,
                cbSize = 0
            };
            IntPtr hWaveIn;
            int mm = waveInOpen(out hWaveIn, WaveMapper, ref fmt, IntPtr.Zero, IntPtr.Zero, CallbackNull);
            if (mm != 0) throw new InvalidOperationException("waveInOpen failed (code " + mm + ")");

            const int BufCount = 4, BufBytes = 4096;
            int hdrSize = Marshal.SizeOf(typeof(WAVEHDR));
            var bufs = new byte[BufCount][];
            var pins = new GCHandle[BufCount];
            var hdrs = new WAVEHDR[BufCount];
            var hdrPin = GCHandle.Alloc(hdrs, GCHandleType.Pinned);
            var hdrPtrs = new IntPtr[BufCount];
            var prepared = new bool[BufCount];
            var unprepared = new bool[BufCount];
            var pcm = new MemoryStream();
            bool hadError = false;
            int nextIdx = 0;
            byte[] resultPcm = null;

            try {
                IntPtr hdrBase = hdrPin.AddrOfPinnedObject();
                for (int i = 0; i < BufCount; i++) {
                    bufs[i] = new byte[BufBytes];
                    pins[i] = GCHandle.Alloc(bufs[i], GCHandleType.Pinned);
                    hdrPtrs[i] = IntPtr.Add(hdrBase, i * hdrSize);
                    hdrs[i] = new WAVEHDR {
                        lpData = pins[i].AddrOfPinnedObject(),
                        dwBufferLength = (uint)BufBytes
                    };
                    if (waveInPrepareHeader(hWaveIn, hdrPtrs[i], hdrSize) != MmsysErrNoError)
                        throw new InvalidOperationException("waveInPrepareHeader failed");
                    prepared[i] = true;
                    if (waveInAddBuffer(hWaveIn, hdrPtrs[i], hdrSize) != MmsysErrNoError)
                        throw new InvalidOperationException("waveInAddBuffer failed");
                }
                if (waveInStart(hWaveIn) != MmsysErrNoError)
                    throw new InvalidOperationException("waveInStart failed");

                while (!stopper.IsSet && epoch == id && pcm.Length < MaxPcmBytes) {
                    bool any = false;
                    int drained = 0;
                    while (drained < BufCount && (hdrs[nextIdx].dwFlags & WhdrDone) != 0) {
                        any = true;
                        drained++;
                        int n = (int)hdrs[nextIdx].dwBytesRecorded;
                        if (n > 0) {
                            pcm.Write(bufs[nextIdx], 0, n);
                            int lvl = ComputeLevel(bufs[nextIdx], n);
                            ui.BeginInvoke(new Action(() => { if (epoch == id) level(lvl); }));
                        }
                        hdrs[nextIdx].dwBytesRecorded = 0;
                        hdrs[nextIdx].dwFlags &= ~WhdrDone;
                        if (!stopper.IsSet && epoch == id && pcm.Length < MaxPcmBytes) {
                            if (waveInAddBuffer(hWaveIn, hdrPtrs[nextIdx], hdrSize) != MmsysErrNoError)
                                throw new InvalidOperationException("waveInAddBuffer failed");
                        }
                        nextIdx = (nextIdx + 1) % BufCount;
                    }
                    if (!any) stopper.Wait(25);
                }

                waveInStop(hWaveIn);
                if (waveInReset(hWaveIn) != MmsysErrNoError)
                    throw new InvalidOperationException("waveInReset failed");
                for (int k = 0; k < BufCount; k++) {
                    int i = (nextIdx + k) % BufCount;
                    int n = (int)hdrs[i].dwBytesRecorded;
                    if (n > 0 && (hdrs[i].dwFlags & WhdrDone) != 0) pcm.Write(bufs[i], 0, n);
                }
                resultPcm = pcm.ToArray();
            } catch {
                hadError = true;
                throw;
            } finally {
                int resetErr = waveInReset(hWaveIn);
                // Wait briefly for the audio driver to clear WHDR_INQUEUE on all buffers.
                for (int wait = 0; wait < 40; wait++) {
                    bool queued = false;
                    for (int i = 0; i < BufCount; i++) {
                        if (prepared[i] && (hdrs[i].dwFlags & WhdrInQueue) != 0) { queued = true; break; }
                    }
                    if (!queued) break;
                    Thread.Sleep(10);
                }
                bool allUnprepared = true;
                int unprepErrFirst = MmsysErrNoError;
                for (int i = 0; i < BufCount; i++) {
                    if (prepared[i]) {
                        int err = waveInUnprepareHeader(hWaveIn, hdrPtrs[i], hdrSize);
                        if (err == MmsysErrNoError) {
                            unprepared[i] = true;
                        } else {
                            allUnprepared = false;
                            if (unprepErrFirst == MmsysErrNoError) unprepErrFirst = err;
                        }
                    }
                }
                int closeErr = waveInClose(hWaveIn);
                // Only unpin buffers and headers whose native ownership was confirmed released.
                for (int i = 0; i < BufCount; i++) {
                    if (pins[i].IsAllocated && (!prepared[i] || unprepared[i])) pins[i].Free();
                }
                if (hdrPin.IsAllocated && allUnprepared && closeErr == MmsysErrNoError) hdrPin.Free();
                if (!hadError && (resetErr != MmsysErrNoError || !allUnprepared || closeErr != MmsysErrNoError)) {
                    throw new InvalidOperationException(
                        "Audio cleanup incomplete (reset=" + resetErr + ", unprepare=" + unprepErrFirst + ", close=" + closeErr + ")");
                }
            }
            return resultPcm;
        }

        static int ComputeLevel(byte[] buf, int count) {
            long sumSq = 0;
            int samples = count / 2;
            if (samples == 0) return 0;
            for (int i = 0; i + 1 < count; i += 2) {
                short s = (short)(buf[i] | (buf[i + 1] << 8));
                sumSq += (long)s * s;
            }
            double rms = Math.Sqrt((double)sumSq / samples);
            int scaled = (int)Math.Round(rms / 120.0);
            return scaled > 100 ? 100 : scaled;
        }

        static byte[] WrapWav(byte[] pcm) {
            using (var ms = new MemoryStream(44 + pcm.Length))
            using (var bw = new BinaryWriter(ms, Encoding.ASCII)) {
                bw.Write(Encoding.ASCII.GetBytes("RIFF"));
                bw.Write(36 + pcm.Length);
                bw.Write(Encoding.ASCII.GetBytes("WAVE"));
                bw.Write(Encoding.ASCII.GetBytes("fmt "));
                bw.Write(16);
                bw.Write((short)1);
                bw.Write((short)1);
                bw.Write(SampleRate);
                bw.Write(SampleRate * 2);
                bw.Write((short)2);
                bw.Write((short)16);
                bw.Write(Encoding.ASCII.GetBytes("data"));
                bw.Write(pcm.Length);
                bw.Write(pcm);
                bw.Flush();
                return ms.ToArray();
            }
        }

        static string TranscribeRemote(string baseUrl, string model, string lang, string apiKey, byte[] wav) {
            string trimmed = baseUrl.Trim().TrimEnd('/');
            string endpoint = trimmed.EndsWith("/audio/transcriptions", StringComparison.OrdinalIgnoreCase)
                ? trimmed
                : trimmed + "/audio/transcriptions";
            string boundary = "----FlashCUAStt" + Guid.NewGuid().ToString("N");
            var body = new MemoryStream();
            Action<string> writeStr = s => {
                byte[] b = Encoding.UTF8.GetBytes(s);
                body.Write(b, 0, b.Length);
            };
            Action<string, string> writeField = (name, val) => {
                writeStr("--" + boundary + "\r\n");
                writeStr("Content-Disposition: form-data; name=\"" + name + "\"\r\n\r\n");
                writeStr(val + "\r\n");
            };

            if (!string.IsNullOrWhiteSpace(model)) writeField("model", model.Trim());
            if (!string.IsNullOrWhiteSpace(lang) && !lang.Trim().Equals("auto", StringComparison.OrdinalIgnoreCase))
                writeField("language", lang.Trim());
            writeField("response_format", "json");

            writeStr("--" + boundary + "\r\n");
            writeStr("Content-Disposition: form-data; name=\"file\"; filename=\"voice.wav\"\r\n");
            writeStr("Content-Type: audio/wav\r\n\r\n");
            body.Write(wav, 0, wav.Length);
            writeStr("\r\n--" + boundary + "--\r\n");

            byte[] payload = body.ToArray();
            var req = (HttpWebRequest)WebRequest.Create(endpoint);
            req.Method = "POST";
            req.AllowAutoRedirect = false;
            req.ContentType = "multipart/form-data; boundary=" + boundary;
            req.ContentLength = payload.Length;
            req.Timeout = 30000;
            req.ReadWriteTimeout = 30000;
            if (!string.IsNullOrWhiteSpace(apiKey))
                req.Headers["Authorization"] = "Bearer " + apiKey.Trim();
            using (var rs = req.GetRequestStream())
                rs.Write(payload, 0, payload.Length);

            using (var resp = (HttpWebResponse)req.GetResponse())
            using (var sr = new StreamReader(resp.GetResponseStream(), Encoding.UTF8)) {
                char[] buf = new char[MaxSttResponseChars];
                int read = sr.ReadBlock(buf, 0, buf.Length);
                string raw = new string(buf, 0, read);
                var ser = new JavaScriptSerializer();
                var obj = ser.Deserialize<Dictionary<string, object>>(raw);
                if (obj != null && obj.ContainsKey("text") && obj["text"] != null)
                    return obj["text"].ToString();
                return "";
            }
        }
    }
}
