<div align="center">
  🌐 <a href="README.md">English</a> | <a href="README_zh.md">简体中文</a>
</div>
<br>

# 🧰 ComfyUI XB-BOX (XB_ToolBox)

---

## 🌟 Core Philosophy

The primary goal of **XB_ToolBox** is to help AI beginners new to ComfyUI quickly master workflows, making local deployment and execution simpler and more convenient. It is a comprehensive ComfyUI extension suite encompassing both front-end interaction and low-level memory scheduling.

- **Unified Parameters:** Integrates frequently used but scattered parameter nodes, allowing you to set essential image and video parameters from a single hub.
- **Visual Learning:** Provides visual chunking and parameter preview nodes, enabling beginners to intuitively understand the concepts of VAE/Encoder chunks, temporal slicing, and overlap effects.
- **UX Enhancements:** Introduces a user-friendly "Mirror Clone Console" (Dashboard) that clones major operation nodes from complex workflows into a unified, clean, and highly efficient control panel.
- **Extreme VRAM Optimization:** Through "Spatiotemporal Chunk Hijacking", "Dynamic VRAM Offloading for UNet/Checkpoints", and "Deep LiteGraph Customization", it allows consumer-grade GPUs to smoothly run massive 14B~22B 3D-DiT video models that would normally cause instant OOM (Out of Memory).

---

![界面截图](docs/01.png)
![界面截图](docs/02.png)


---

## 🗺️ What's inside — 142 nodes

| Area | Nodes | Highlights |
|------|:---:|---|
| 🎛️ Media parameters & I/O | 7 | Image / Video Params Master, Hailuo H3 params, Video Loader & Combine, Master Parameter |
| 🧊 VRAM optimization | 25 | 17 official-node wrappers with tiered cleanup, Block Swap, SageAttention, GGUF loaders V1–V3 |
| 🎬 Long-form video relays | 19 | InfiniteTalk / SCAIL / Wan Animate infinite relays, LTX-2.3 streamer, Video Merger, Storyboard Slicer, Digital-Human params |
| 🎥 Wan node family | 24 | I2V, first/last frame, VACE, Fun, Camera, Phantom, HuMo, SCAIL, Dancer, Sound, InfiniteTalk — all with VAE tiling |
| 🎵 Audio & speech | 16 | Audio Slicer ×4, CosyVoice3 ×10, Play Sound, Audio Spectrum Pro |
| 🧠 Local LLM (XB-llama) | 17 | Loaders, instruct, parameters, prompt enhance / reverse, storyboard, MiniMax H3 presets |
| 🖼️ Image presets | 4 | Image Prompt Preset / Pro, Qwen2.1 preset, ShenBi board |
| 🖼️ Model-specific encoders | 3 | FLUX multi-image, Qwen image-edit (+ Plus) |
| 🎨 Super routers | 2 | Bernini prompt router, K2 style router |
| 🎵 YuE2 music | 5 | Style prompt, lyrics, score workbench, cover prep, transcription intake |
| 🎵 ACE Music Flash | 5 | Caption, lyrics, plan (BPM/key/metre), 200 examples, preflight |
| ✂️ Segmentation | 2 | ONNX human segmentation with a GPU (DirectML) path on AMD |
| 💬 Comic | 3 | Dialogue parser, exact-coordinate text renderer, auto bubble renderer |
| 🧰 Utilities & wiring | 11 | Batch loaders, image scale, list dispatcher, string merge, reference-any, status switch, label, MSR, name broadcasters |
| 📊 Hardware dashboard | 1 | Live VRAM / RAM / CPU / GPU / disk panel |

> Counts are read straight from `NODE_CLASS_MAPPINGS` in `__init__.py`.

---

### ✨ Core Nodes

#### 1. 🎬 Media Parameters & Spatiotemporal Visualization

- **🖼️ Image Parameters Master**: Controls core image generation parameters (Width, Height, Batch Size, Strength) in one place. Enforces safe steps to prevent invalid inputs and automatically aligns dimensions when a fixed aspect ratio is selected.
- **🖼️ Outpaint Board**: Builds a canvas from aspect ratio + width/height + alignment multiple (width and height follow each other through the ratio, step = alignment multiple), then places the upstream image wherever you drag it in the live preview (corner drag = aspect-locked resize, middle drag = move, wheel while hovering = resize by the alignment step). Padding uses the selected color; outputs image + mask (padding = 1, image = 0, unioned with the optional mask input) + `params` (original image / source size / placement rect / feather). Optional feathering (default 0 = original pixels untouched) softens the seam. The boundary frame is fixed, and the placement is stored normalized so changing the canvas size never needs re-placing; overflow is cropped. After one run the preview overlays the **final mask as a red wash (the region the model will repaint)**, also labelled `红 = 重绘区` in the status row; it disappears as soon as any parameter or the placement changes so you never see a stale mask. Resampling algorithm is selectable (bicubic / lanczos / area / bilinear / nearest-exact) and is skipped entirely when the size already matches.
- **🖼️ Outpaint Merge**: Takes the sampled/decoded canvas + `params` and pastes it back onto the original image — pixels inside the placement rect come from the original bit-exactly, everything outside from the generated canvas, with an optional ((N-d)/N)² feather band and an optional color match (estimated only on pixels the model did not change). **Whatever the model did to the original region is discarded.**
- **🖼️ Mask Add**: Paint a mask, then it **crops around the mask** (each side expands by 40% of the mask's short side, out-of-bounds pixels are edge-replicated) and scales to the sampling size (`megapixels` + `resolution_steps` 8/16/24/32…64 + resampler). Live preview: **free mode** paints with the left button (wheel = brush size, Alt+drag = erase), **box mode** drags out rectangular regions (any aspect ratio, move / resize from corners), right-click deletes the item under the cursor, empty area clears all, refreshing the image clears every mask; `Ctrl+Z` / `Ctrl+Y` undo/redo (the preview shows only what you painted — the crop window is computed server-side). Only a handful of knobs: resampler, megapixels, resolution steps, crop-to-mask (default on), removal tint (tints the mask region with the mask colour at 40% into the image, ready for a "remove the green area" prompt). The mask is **hard-edged and binary — never blurred or dilated** (holes are filled), because a fuzzy mask makes removal LoRAs miss the marked region. Outputs image / mask / `params` / width / height / mask-empty (an empty mask falls back to the whole image).
- **🖼️ Mask Merge**: Takes the generated image + `params`, colour-matches using only pixels outside the mask (gain + offset), upscales back to the original crop pixels and pastes along the mask at **the original image resolution** — everything outside the mask (and outside the crop) stays bit-exactly original. **Whatever the model did outside the mask is discarded.** Knobs: colour-match strength (default 0.5) and **seam feather** (percentage, default 5) which softens the blend band at paste-back time only (expand 0.8×px + Gaussian σ=px, px = mean mask side × %, plus sub-1/255 dithering against 8-bit banding); 0 = hard edge, try 3–8 when a seam shows. The mask fed to the model always stays hard-edged.
- **🎬 Video Parameters Master**: Manages Width, Height, Frames, and FPS (Integer/Float). Features a geek-level "Auto-Manual Transmission Engine" that smoothly snaps to official pre-trained "Golden Buckets" (e.g., 480x832, 544x960) and strictly locks the physical frame count to the safe `1+8N` rule. Dynamically displays video duration based on frame rate.
- **🧊 Spatiotemporal Chunk Visualization**: An exclusive dual-zone radar! The 2D left panel visualizes spatial image chunks and overlap values, while the 3D right panel uses a painter's algorithm to render temporal cylinder stacks. Saves beginners from the exhaustion of blind parameter tuning.
- 🧊 **Storyboard Image Slicer:** Offers multiple modes to slice common 4-grid, 6-grid, 9-grid... images all at once and output multiple individual images. This makes image-to-video or start/end frame video generation much more convenient, and is highly effective for creating short dramas.
- **📟 VRAM Calculator & Data Radar**: Predicts VRAM footprint for WAN/LTX models under different quantizations (FP8/GGUF) and weighs tensor volumes with MB-level precision. Significantly reduces trial-and-error costs by helping users choose models fitting their VRAM capacity.

#### 2. 🧊 VRAM Optimization

- **🧊 Official Sampler / VAE Wrappers (12)**: call the official ComfyUI nodes verbatim — dynamic `INPUT_TYPES`, `**kwargs` passthrough, zero changes to the underlying algorithm — and inject a tiered VRAM cleanup (`不做任何清理` / `卸载显存模型` — offload models to RAM, VRAM freed instantly / `卸载全量模型` — additionally drop model references and GC so both VRAM and RAM are released, models reload on next use) before each run. Covers `KSampler`, `KSamplerAdvanced`, `SamplerCustom(+Advanced)`, `VAEDecode(+Tiled / TiledImage)`, `VAEEncode(+Tiled / TiledImage / ForInpaint)`, plus legacy `ROCm`-named aliases for old workflows (the 4 legacy sampler IDs, 3 legacy VAE decode IDs and 1 legacy VAE encode ID are auto-upgraded to the new nodes on load and no longer appear in the node menu).
- **⚡ Auto un-tiled decode / encode**: when the tile size covers the whole image, both tiled decoders switch to the official plain `VAEDecode` and the tiled image encoder switches to plain `VAEEncode` (the official 2D tiled paths run 3 tiled passes and average them; measured 40%~60% faster at 1024²).
- **✂️ Block Swap (UNet / Checkpoint)**: forcibly parks the first N transformer blocks and the text/image embedding layers in system RAM, trading time for space.
- **🧠 SageAttention Accelerator / Sage + Block Swap Duo**: mount the attention-acceleration patch alone (auto / PyTorch SDPA / comfy-kitchen), or combined with physical block swapping in one node.
- **📦 GGUF Model Loaders V1 / V2 / V3**: all-in-one loaders stacking GGUF UNet + GGUF CLIP + LoRA (multi-slot) + VAE + Sage + Block Swap. V2 adds high/low-noise UNet pairs, V3 adds dual CLIP and dual VAE.

#### 3. 🎛️ Workflow Deployment Assistants

- **🎛️ Param Bus & Relay Nodes**: an ultra-compact `AnyType` bus that holds every shared parameter (model, VAE, prompt, size, FPS, cleanup tier) plus a matching relay node that executes one segment and passes the accumulated result on. One node replaces a 10-node subgraph and sets your workflow free from "noodle wire" chaos.
- **🧰 Small tools that save a workflow**: list dispatcher (split one list into N outputs), reference-any (single-select switch over dynamic slots), node status switch (mute/bypass a target node from a boolean), string merge, name broadcasters, canvas label, Play Sound.
- **📊 Mirror panel**: the hardware dashboard clones the numbers you care about into one always-visible strip — see §13.

#### 4. 🎬 Long-form Video Relays

A two-minute talking-head clip will OOM in a single pass on almost any GPU. These nodes split the job into reusable relay hops: a **Param Bus** holds every shared parameter (model, VAE, size, FPS, prompts, cleanup tier) and each **Relay Node** runs one segment (encode → sample → decode → trim → accumulate), then hands the accumulated result to the next hop.

- **🎵 InfiniteTalk Param Bus / Relay** — single speaker, dual speaker, multi-reference, and an all-in-one variant; the bus encodes the audio once and slices it per segment automatically.
- **🏃 Wan Animate Param Bus / Relay** — motion transfer from a driving video, same relay pattern.
- **🆕 SCAIL Param Bus / Relay** — SCAIL pose-driven video relay.
- **🔄 LTX-2.3 Infinite Streamer** — single-sample (8-step) long-form streamer with guide stitching.
- **🎬 Video Merger / Storyboard Slicer / Digital-Human params** — merge clips, slice grid storyboards into panels, and one-stop parameter + audio preparation for digital-human workflows.

#### 5. 🎥 Wan Node Family (24)

Re-implementations of the Wan video nodes with **VAE tiling** built in (spatial + temporal chunking to flatten the decode peak): `ImageToVideo`, `FirstLastFrameToVideo`, `VaceToVideo`, `FunControl` / `FunInpaint`, `Camera`, `PhantomSubject`, `HuMo`, `SoundImageToVideo` (+ Extend), `SCAIL` (+ Pro), `Dancer` (+ Dance Switcher and Dancer Combo), `InfiniteTalkToVideo` (single / dual / legacy mode switch), `Wan22ImageToVideoLatent`.

> These are graph members only — the Wan **model / sampler / VAE / text-encode** nodes come from [ComfyUI-WanVideoWrapper](https://github.com/kijai/ComfyUI-WanVideoWrapper). `XB_WanAnimateToVideo` and `XB_WanCompileSettings` are fully self-contained.

#### 6. 🎵 Audio & Speech (16)

- **📊 Audio Spectrum Pro** — renders an audio track into a dynamic spectrum image sequence: **Ring** (outward / inward, with canvas space reserved for the spectrum) and **Bars** (horizontal / mirrored). Bar heights are normalized to each band's own peak percentage (with a 1% global-peak floor) using a fast-rise / smooth-decay envelope (adjustable Attack / Decay), and frame count follows the audio duration. Log scale runs 40Hz–16kHz with a long window for low-frequency resolution and a short window for high-frequency timing; linear scale covers 20Hz–12kHz so upper bars stay active. Supports mono/left/right/split stereo, color presets, glow, bass pulse, and particles (ring-scattered vs bar-rising layouts). Outputs IMAGE + pass-through AUDIO + FPS, ready for video combining; transparent background outputs RGBA. For a transparent video in Save Video use format `mov` (or `mkv`) + codec `prores`.
- **🎵 Audio Slicer ×4** — waveform display with draggable cut handles: basic, V1 (single speaker), V2 (two speakers + gap), V3 (advanced, dual-track mixing).
- **🔊 CosyVoice3 ×10** — model loader (auto-download + cache), zero-shot cloning, cross-lingual synthesis, instruct-style control, speaker-preset save / clone, voice conversion, multi-speaker dialog, audio crop. Presets are stored as CosyVoice-compatible `.pt` files, so you never re-upload the reference clip.
- **🔊 Play Sound** — play a notification when a workflow finishes.

#### 7. 🧠 Local LLM Prompt Suite (XB-llama, 17)

Local LLM/VLM inference for prompt work: model loader (+ Pro, which folds every inference parameter into one panel), instruct, reasoning parameters, unload / clean-state, bbox extraction, code-block unpacking, prompt **enhancer**, prompt **reverse** (a five-in-one node: loader + parameters + API settings + preset + instruct), storyboard enhancer / instruct / processor (+ Pro), MiniMax H3 prompt presets (`fl2va`, `ref2va`) and the role/scene dispatcher.

Both a **local model** and an **online API** backend are supported; API keys live in the ComfyUI `user` directory and are never written into the workflow.

#### 8. 🖼️ Image Prompt Presets (4)

- **🖼️ Image Prompt Preset** — one node replacing "prompt box + aspect-ratio node + official empty latent", with step-locked width/height and ratio linking.
- **🖼️ Image Prompt Preset Pro** — the same, plus built-in LLM prompt enhancement / reverse.
- **🖼️ Qwen2.1 Prompt Preset** — preset + element panel, wired to the official Load CLIP + Generate Text chain.
- **🖌️ ShenBi** — an input-less paint board (create / edit modes) that outputs a strictly on-resolution image.
  > The preview window reads files from **this server's** `input` dir (boards live in `input/xb_shenbi/`).
  > A workflow only stores the file name, so after copying it to another machine (local ↔ cloud) the window
  > falls back to a blank canvas and explains why in the badge / browser console. The window itself needs a
  > recent ComfyUI frontend (DOM widgets).

#### 9. 🖼️ Model-specific Encoders (3)

- **FLUX Multi-Image Encode** — resize → VAE encode → ReferenceLatent chained, with image slots auto-expanding up to 9.
- **Qwen Image-Edit Encode (+ Plus)** — ports of the official `TextEncodeQwenImageEdit` / `...Plus`, dynamic image slots up to 9.

#### 10. 🎨 Super Routers (2)

**Bernini Prompt Router** and **K2 Style Router** rewrite heavy multi-switch subgraphs (Fast Muter + Any Switch chains) as a single native node, so the front-end cost of refreshing and dragging drops from O(n) hidden nodes to O(1).

#### 11. ✂️ Segmentation & Comic (5)

- **✂️ Human Segmentation** — ONNX u2net (RMBG-1.4) model loader plus a mask / cutout node, running on the GPU through DirectML on AMD.
- **💬 Comic ×3** — parse dialogue out of a script, render text at exact coordinates, or auto-detect white speech bubbles and fill them in.

#### 12. 🧰 Utilities & Wiring (11)

Batch folder / batch images (muted inputs are skipped), batch image scale (N-in / N-out), list dispatcher, string merge (with a per-segment newline option), reference-any, node status switch, canvas label, MSR multi-image → frame sequence, and UNet / CLIP name broadcasters.

#### 13. 📊 Hardware Dashboard (1)

**XB 📊 Memory Visualization** — a live panel for VRAM / RAM / CPU / GPU / disk / pagefile, with a per-model VRAM breakdown, an aimdo page-residency heatmap, history graphs, themes, and a docked mini-bar that pins to the ComfyUI top bar. Full guide: [docs/XB_MemoryVisualization_manual.md](docs/XB_MemoryVisualization_manual.md).

#### 14. 🎵 YuE2 Music

YuE2 is a white-box song generator: it plans an editable ABC score from style + lyrics, then renders audio from that score. These nodes bring the official skill's symbolic-layer workflow into ComfyUI (the ABC parser is an in-node port of the official bounded-dialect implementation, standard library only, nothing leaves your machine).

- **🎵 YuE2 Style Prompt**: Builds the official six-part `style` string (Language / Genre / Vocal / Tempo / Instruments / Musical Characteristics) with 13 one-click recipes and a genre library. Also exposes `max_duration` and `seed`, so the planner and the renderer share one seed for reproducible plans. Structure, key and meter stay out of `style` — they belong to the lyrics tags and the score.
- **🎵 YuE2 Lyrics**: Section tags with a picker (the official **eight-tag** vocabulary + community spellings + your own `[custom]` tags), a one-click instrumental skeleton, and singability checks (implementation notes leaking into lyrics, round-bracket role labels that get sung, empty sections, per-line syllable counts, and whether a tag is official).
- **🎵 YuE2 Score Workbench**: Inspect / strip chords / move the vocal melody to `Ins` / use an edited score, with the official rule set (grid, `Z2–Z4` compression, chord vocabulary, ties). Emits the processed score plus a readable report whose first line is the mode suggestion (`full` vs `melody`). Note the score carries **no instruments** — set those in the style node. Option names stay short; every explanation lives in the widget tooltip.
- **🎵 YuE2 Transcription Intake**: Reads SheetSage2 output (`score.abc` / `events.json`) from a folder or file, applies the mechanical normalizations from the official repair table (Markdown fences, BOM, curly quotes, `M:C`, `Q:81`, `K:B minor`), validates against the native dialect and emits a usable score. Semantic repairs (unrolling repeats, quantizing tuplets, adding rests) are deliberately left to you, with the official validator's own message shown.
- **🎵 YuE2 Cover Prep**: Builds cover conditions — which voice to keep x how to handle the harmony — and the harmony choice literally sets the downstream mode (chord-free → `melody`, a true cover; keep chords → `full`, closer to a re-record). The report carries the before/after event comparison and the official cover flow. A cover only supplies a symbolic melody; it does not preserve the source singer's identity or waveform.

Requires a ComfyUI build that ships the native `YuE2GenerateABC` / `YuE2GenerateMusic` nodes (bring them in with the official text-to-music workflow). The nodes here only emit STRING/FLOAT/INT, so they load on any build.

**Where each official capability lives** (so nothing is duplicated or missing):

| Official capability | Where it is |
|---|---|
| Planning/rendering parameters — `mode`, `max_abc_tokens`, `temperature`, `top_p`, `top_k`, `repetition_penalty`, `penalty_window`, `cfg_scale` | The official `YuE2GenerateABC` / `YuE2GenerateMusic` nodes. This package only feeds `style` / `max_duration` / `seed` into them. |
| Style, lyrics, section tags | 🎵 YuE2 Style Prompt / 🎵 YuE2 Lyrics (the official eight-tag vocabulary + community spellings + custom tags) |
| ABC inspect / strip chords / move voice / event compile / difference review | 🎵 YuE2 Score Workbench (a port of the official bounded-dialect implementation) |
| Cover conditions (chord-free → `melody`, keep chords → `full`, voice selection) | 🎵 YuE2 Cover Prep |
| Decoder choice (`YuE2-Vae` for listening, `YuE2-Vae-legacy` for benchmark reproduction) | Determined by the VAE you load; re-decoding cached latents needs no new generation. |
| Audio→score transcription (SheetSage2) **itself** | Not here — it needs a separate Python environment (Python 3.10/3.11 + torch 2.8/cu126). Use 🎵 YuE2 Transcription Intake to bring its `score.abc` / `events.json` back into the graph. |
| MERT2 features, `yue2 batch`, the `listen.py` HTML player, SongBench scoring | Not here — they are delivery/evaluation tooling rather than graph nodes. |

Handy official behaviours the nodes surface for you: `off` mode is automatic when the ABC input is empty, a truncated score fails structure validation, `mode=melody` rejects any chord symbol, and the planner and renderer can receive **different** lyrics (section-tags-only for planning, real words for singing).

**Instrumental needs three things, not just a style setting.** The official instrumental entry point (a) prefixes `Instrumental, ` and (b) forces four suppression conditions — `no vocals, no singing, no choir, no spoken words`. The style node now does exactly that when you pick 纯音乐. But style alone cannot remove singing: the score's `Vocal` voice must have **no sounding notes** (Score Workbench → "Vocal to Ins"), and the lyrics must be empty or section tags only (Lyrics node → "纯音乐骨架"). The official docs still say a file check cannot prove the absence of vocal leakage — confirm by listening.

---

#### 15. 🎵 ACE Music Flash

ACE Music Flash is a four-stage pipeline: the language model writes a **plan** (BPM, key, metre, language), optionally a **score** in ABC notation, then the music tokens; a DiT renders those tokens to 48 kHz stereo. Generation stays in the official `ACE Music Flash Generate ABC` / `Generate Music` nodes — the five nodes here only write the two texts and pre-flight them. Full manual: [docs/XB_ACE_Music_Flash_手册.md](docs/XB_ACE_Music_Flash_手册.md).

- **🎵 ACE Caption**: 28 genre families + the 88 official styles + **20 recipes** (Pop Rock, Gospel, Synthpop, Punk Rock, Hard Rock, Disco, Synthwave, R&B, Cinematic…) → one English caption, output only `caption`.
- **🎵 ACE Lyrics**: section-tag picker plus **arrangement-note presets** (the official `[Chorus - Full Band, Stacked Harmonies]` style: 85% of the 2189 tags in the 200 official examples carry one). Three insert modes (tag only / tag + note / note only), font-size and panel-size controls in the toolbar; output only `lyrics`.
- **🎵 ACE Plan**: six dropdowns (BPM / key / mode / metre / language / auto-or-manual) → the official YAML plan. Wire it into the `plan` input that appears on both official nodes when `Plan mode = use supplied plan`. The summary and any format warning show inside the node.
- **🎵 ACE Examples**: the official 200 prompts (30 languages, 40 instrumentals) offline, labelled `id｜language｜family · style`, filling caption and lyrics in one pick.
- **🎵 ACE Preflight**: passes `caption` and `lyrics` through unchanged and shows a two-part report inside the node (`歌词 ⚠️ 有待改进：…` / `设定 ✅ 通过验证`). Checks never block generation; the one that really matters is the 4096-character caption+lyrics truncation.

**Option format.** Caption options keep only wording that appears verbatim in the official docs or the 200 official examples, shown as `[中文] english`: the bracket holds the Chinese meaning and the rest is what actually lands in the caption (e.g. `[女声] female vocal`). Genre, style and genre-fusion options are translated the same way while keeping the official English value (`[另类摇滚] Alternative Rock`). The community wording we used to offer (duet, child, rap, breathy, husky, ethereal, smooth, raspy, mysterious, pedal steel, erhu, dizi, sitar…) and the whole energy-arc dropdown were removed. Matching stays auditable via `tools/_gen_ace_sources.py`; the provenance still does not guarantee the model obeys. Section-tag buttons in the lyrics panel show a Chinese meaning plus the English tag (`[合唱]Chorus` inserts `[Chorus]`).

Notes: the official evaluated DiT recipe is **cfg 1.0 / 15 steps (`ab3`)**; the 50-step `euler` + cfg 5 graph is a different, more expensive point. A plan's caption, if present, overrides the node caption, and a plan's `duration` line is always overwritten by the node's duration.

---

### 📦 Installation

**Method 1: ComfyUI Manager (Recommended)**
Search for `XB_ToolBox` in the ComfyUI Manager and click install.

**Method 2: Manual Git Clone**
Navigate to your ComfyUI `custom_nodes` directory and run:

```bash
git clone https://github.com/wjluoxiao/XB_ToolBox.git
```

(Note: the core architecture relies purely on the native ComfyUI ecosystem — elegant Python/JS, no patched libraries. Some node groups do import extra packages; see below.)

#### 🔧 Dependencies

Most nodes are dependency-free, but a few groups import extra packages. Install them all with:

```bash
pip install -r requirements.txt
```

| Node group | Packages |
|---|---|
| Audio slicer, video I/O | `av`, `imageio-ffmpeg` |
| Comic text detection | `easyocr`, `opencv-python` |
| Human segmentation | `onnxruntime` (on AMD use `onnxruntime-directml`) |
| Hardware dashboard | `psutil`, `pythonnet` (bundles `LibreHardwareMonitorLib.dll`) |
| Local LLM (XB-llama) | `diskcache`, `gguf`, and **`llama-cpp-python`** — install that one manually to match your GPU |
| CosyVoice3 | `modelscope`, `huggingface_hub`, `transformers`, `librosa`, `soundfile`, `HyperPyYAML`, `omegaconf`, `hydra-core`, `conformer`, `openai-whisper`, `tiktoken`, `scipy`, `einops`, … |
| Audio waveform endpoint | `aiohttp` |

**Optional companion extensions** — a few groups expect these to be installed:

| Feature | Needs |
|---|---|
| Wan nodes & relay pipelines | [ComfyUI-WanVideoWrapper](https://github.com/kijai/ComfyUI-WanVideoWrapper) — supplies the Wan model loader / sampler / VAE / text-encode nodes |
| GGUF model loaders | [ComfyUI-GGUF](https://github.com/city96/ComfyUI-GGUF) |
| YuE2 preset nodes | A ComfyUI build that ships `YuE2GenerateABC` / `YuE2GenerateMusic` |

Nodes that are fully self-contained say so in their own docstring.

---

### 🗃️ Repository layout

One feature per folder; the root only keeps the assembly entry points:

```text
XB_ToolBox/
├─ __init__.py               node registration + route wiring
├─ prestartup_script.py     startup cleanup (ComfyUI convention: must stay at root)
├─ nodes/                    node implementations
│  ├─ core/                 parameter bus / relay / label / string / switch / accel
│  ├─ image/                prompt presets / encoders / scale / segmentation / comic
│  ├─ video/                Wan / LTX / Hailuo / digital human / video I-O
│  ├─ audio/                audio slicer / YuE2 / play sound
│  ├─ llm/                  XB-llama / GGUF loaders
│  ├─ hardware/             VRAM & memory monitoring
│  └─ cosyvoice3/           CosyVoice3 node package
├─ libs/                    node-free logic (xb_paths / xb_presets / xb_gallery / xb_skills / yue2_* …)
├─ jzl_workflows/           "JZL Workflows" (data + routes + icon/style)
├─ web/                     frontend assets (formerly js/)
├─ locales/ docs/ tests/    i18n / docs / tests
├─ tools/                   one-off dev scripts (not used at runtime)
├─ support_llama/ xb_skill/ video_formats/    data folders
└─ LibreHardwareMonitorLib.dll
```

---

### 🗂️ JZL Workflows (sidebar entry)

Once XB_ToolBox is installed, ComfyUI's sidebar gains a **"机智罗 / JZL Workflows"** entry,
sitting right above the built-in **Templates** tab. Clicking it opens a **centered panel** laid out
like the official Templates browser:

- **Left**: brand header + category list (folder icon + count), with "All" pinned on top
- **Right**: three tabs **Workflows / Prompts / About** on the first row (✕ at the far right); the
  second row holds each tab's own tools — the "All types" dropdown and search box live here
- **Workflows**: an "All types" dropdown (image / video / music / speech / text, with counts) and
  thumbnail cards — every card reserves two title lines, the model tag is pinned to the bottom-left,
  and GGUF cards carry a red badge
- **Prompts**: 14 built-in structured prompts shown as a 3-column card grid, filterable by type
  (text-to-image / image edit / text-to-video / image-to-video / video edit); hover a card for a
  large preview and the read-only full text, click “Copy” to copy. Effect images go next to the
  `.txt` files under `xb_skill/XB_ImagePromptPreset/<locale>/` with the same base name
- **About**: usage notes, FAQ and links

A card click opens the workflow in a new tab as an independent clean copy. `Esc` / backdrop click /
✕ closes it. No ComfyUI frontend files are patched, so frontend upgrades won't break it.

Everything for this feature lives in **`jzl_workflows/`**:

```text
XB_ToolBox/
  jzl_workflows/
    __init__.py        registration entry (root __init__.py calls it)
    routes.py          routes: index / workflow / preview / icon+css / prompts
    workflows/
      index.json       English index
      index.zh.json    Chinese index (same shape as comfyui-workflow-templates)
      Anima/
        anima_01.json            the workflow itself
        anima_01-1.webp          preview image; a placeholder card is shown if missing
      Ace-Music/ …     one folder per category (folder name = the index `title`)
    web/
      xb_workflow_gallery.css
      xb_icon_dark.png / xb_icon_light.png
  web/jzl_workflows/
    xb_workflow_gallery.js       panel script (must stay under web/ to be loaded)
```

To add a workflow: drop the JSON into `jzl_workflows/workflows/<category>/` (ASCII file name), add
an entry to both index files (`name` must match the file name), and put the preview next to it as
`<name>-1.webp`.

Each card click opens a **fresh, independent copy** (new workflow id + an unused tab path), so your
edits are never reset by us and the bundled JSON files are never touched. Save locally (`Ctrl+S`)
and the copy is yours from then on; loading the card again gives you another clean copy
(named `Title (2)`, `Title (3)`, ... if the earlier one is still around).

The bundle currently ships **19 categories / 91 workflows**. A whole batch is synced with a
script; the source folder is laid out as `<category>/<NN>-<title>.json` and the preview image is
the `界面图.png` at its root:

```bash
python tools/import_jzl_workflows.py "Y:\ComfyUI_LX\workflows\0"             # full sync
python tools/import_jzl_workflows.py "Y:\ComfyUI_LX\workflows\0" --only "Qwen-image-2.1"   # one category
python tools/import_jzl_workflows.py "Y:\ComfyUI_LX\workflows\0" --only "MiniMax-H3" --append   # add only
python tools/import_jzl_workflows.py "Y:\ComfyUI_LX\workflows\0" --dry-run   # preview the mapping
```

> When the source folder only holds a few categories, pass `--only` — a full sync would delete the
> rest. To merely add a few new workflows, put just those files in the source folder and pass
> `--append`: slug numbers follow the file-name prefix and existing entries are kept.

#### 🔄 Update check

The plugin version is shown right after the “Developer mode” button (read from `pyproject.toml`,
never hard-coded). On ComfyUI startup the backend silently asks GitHub once for the latest release
and never talks to the network again (it reads the tag from the `releases/latest` redirect,
avoiding the rate-limited API):

- When a newer release exists the label turns into `v0.11.23 · New version available v0.12.0`
  and a small red dot appears on the “JZL” sidebar icon
- Clicking the label opens the GitHub releases page — nothing is downloaded or overwritten for you
- The result lives in memory only and `GET /xb_toolbox/update` just reads it; offline or blocked
  networks are skipped silently

#### 🛠 Developer mode

The rightmost button in the tab row is **Developer mode**. With it on, open a bundled workflow,
then press `Ctrl+S` (or click “Save to bundle” in the orange banner) to write the current canvas
**straight back** over `jzl_workflows/workflows/<category>/<name>.json` — handy for tweaking bundled parameters.

- The overwrite is **direct — no backup is kept**, so keep a local copy first if unsure
- `POST /xb_toolbox/dev/save/<category>/<name>.json` only accepts workflows listed in the index; `index*.json` is read-only
- Writes go through a temp file + atomic replace, so a half-written file can't happen
- Closing the panel exits the mode; if the panel auto-closed because you opened a card, the mode
  stays on so you can keep editing and saving
- “Exit developer mode” in the banner leaves it manually at any time

---

### 🙏 Credits

XB_ToolBox stands on the shoulders of the ComfyUI ecosystem. Several nodes are ports, wrappers or adaptations — thanks to their authors:

- **VideoHelperSuite (VHS)** — the video loader/combine and audio-slicing logic derive from VHS.
- **rgthree-comfy** — `XB_ReferenceAny` fuses Fast Muter + Any Switch.
- **ComfyUI-KJNodes** — `XB_StringMerge` is reworked from `JoinStringMulti`; the SageAttention node keeps the original KJNodes design.
- **ComfyUI-Custom-Scripts (pysssss)** — `XB_PlaySound` is an independent re-implementation.
- **ComfyUI-GGUF (city96)** — the GGUF loaders wrap its official nodes.
- **ComfyUI-WanVideoWrapper (kijai)** — companion extension for the Wan family.
- **ComfyUI-MemoryVisualization (kijai)** — the hardware panel started from this project and has since grown its own themes, docking and metrics.
- **ComfyUI-llama-cpp_vlm** — the `XB-llama` nodes are adapted from it.
- `XB_KSampler` and friends call the **official ComfyUI nodes** verbatim and only add cache cleanup.

---

📝 License
This project is open-sourced under the Apache-2.0 License. It guarantees the freedom to share while protecting the patent defense rights of the core architecture code.

---