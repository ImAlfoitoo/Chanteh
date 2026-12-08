---
name: oss-audio-denoising-and-music-fp
description: Free, zero-API neural speech denoising & noise cancelling (DPDFNet 48kHz / DPDFNet8 / GTCRN via sherpa-onnx + DeepFilterNet/RNNoise patterns) and robust multi-stage music recognition preprocessing (voiceover mid-side attenuation, noise suppression, slowed/nightcore tempo compensation, and Whisper lyrics fallback) for Chanteh.
---

# OSS Neural Audio Noise Cancelling & Robust Music Recognition

## Verified GitHub Repositories & Engines (Zero Paid APIs)

### 1. Neural Speech Enhancement & Noise Cancelling
- **`k2-fsa/sherpa-onnx`** (Apache-2.0, PyPI `sherpa-onnx`) — cross-platform ONNX Runtime speech enhancement supporting **DPDFNet** (`Ceva-IP/DPDFNet`) and **GTCRN** (`Xiaobin-Rong/gtcrn`, MIT, 48.2K params):
  - `dpdfnet2_48khz_hr.onnx` (~10.3 MB): Full-band **48 kHz** high-resolution speech denoising (preserves studio vocal clarity with zero muffled telephone cutoff).
  - `dpdfnet8.onnx` (~14.1 MB): Deepest 16 kHz noise suppression for heavy wind, street traffic, crowd chatter, and microphone hum.
  - `gtcrn_simple.onnx` (~523 KB): Ultra-lightweight MIT fallback denoiser.
- **`Rikorose/DeepFilterNet`** (5.1k★, Dual MIT/Apache-2.0) — full-band deep filtering (`DeepFilterNet3`).
- **`modelscope/ClearerVoice-Studio`** (4.7k★, Apache-2.0) — MossFormer2 48kHz speech enhancement & separation.
- **`xiph/rnnoise`** (6.0k★, BSD-3-Clause) — classic real-time 48kHz recurrent denoiser.
- **`facebookresearch/demucs`** (10.4k★, MIT) — source separation for vocals/accompaniment.

### 2. Robust Music Recognition & Audio Fingerprinting
- **`shazamio/ShazamIO`** (1.0k★, MIT) — async acoustic constellation matching.
- **`acoustid/chromaprint`** (1.4k★, MIT/LGPL) — exact/near-identical audio fingerprint matching.
- **`worldveil/dejavu`** (6.8k★, MIT) & **`dpwe/audfprint`** (624★, MIT) — landmark constellation hashing with onset/noise tuning.
- **`toots/ithaca`** & **`boltholds/songrec`** — pitch/tempo-invariant matching (`Slowed + Reverb` / `Nightcore` compensation) and hybrid ASR lyrics fallback when acoustic fingerprints fail.

## Chanteh Production Pipelines

### Noise Cancelling (`modules/noise_cancelling/`)
1. Convert any incoming voice, audio, or video audio track to clean mono WAV (48 kHz for `natural` / `strong` DPDFNet2 48kHz; 16 kHz for `extreme` DPDFNet8).
2. Run `sherpa_onnx.OfflineSpeechDenoiser` on local models inside `models/denoise/` (with safe FFmpeg spectral fallback if a model file is absent).
3. For `natural` mode, blend 12% of the filtered dry signal back into the neural wet output to preserve warm room presence and prevent over-processed robotic voice.
4. Apply 2-pass linear EBU R128 `loudnorm` (`I=-16, TP=-1.5, LRA=11`) and re-mux losslessly (`-c:v copy`) when the source was a video.

### Multi-Stage Music Fingerprinting (`modules/music_finder/`)
1. **Pass 1 (Raw 00:00):** Fast match for clean tracks.
2. **Pass 2 (Energy-Guided Peak Window):** Compute RMS energy across overlapping 12s windows and sample the most musically active segment (skipping silent intros/outros).
3. **Pass 3 (Noise-Suppressed & Voiceover-Reduced Stereo Isolation):**
   - For stereo clips (e.g., Instagram/TikTok reels with centered speaking voiceover), attenuate mono center (`stereotools=mlev=0.18:slev=1.25`) + bandpass (`80Hz–14kHz`) to expose background music.
   - Also test neural/spectral denoised + loudness-normalized audio for noisy phone/ambient recordings.
4. **Pass 4 (Remix Tempo/Pitch Compensation):** Test `+16%` speedup (`asetrate=44100*1.16,aresample=44100`) for `Slowed + Reverb` edits and `-14%` slowdown (`asetrate=44100*0.86,aresample=44100`) for `Nightcore / Sped-up` edits.
5. **Pass 5 (Offline Whisper Lyrics Fallback):** If all acoustic passes fail, transcribe a clean 16s segment locally with `faster-whisper` and query multi-source metadata (`iTunes` + `Deezer` + `SoundCloud`), transparently attributing `Lyrics Match` when found.
