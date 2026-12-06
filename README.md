# ComfyPromptStudio

A small local web UI on top of [ComfyUI](https://github.com/comfyanonymous/ComfyUI) for generating images on your own PC.
Write a prompt (Vietnamese or English), pick a style, and the studio builds the ComfyUI graph, sends it to your local ComfyUI and shows the results.

Giao diện web nhỏ chạy trên máy của bạn, nằm trên ComfyUI để tạo ảnh local: viết mô tả (tiếng Việt hoặc tiếng Anh), chọn style, Studio tự dựng graph và gửi sang ComfyUI. Giao diện hiện bằng tiếng Việt.

> Everything runs locally. No cloud service is required. Free and open source (MIT) — fork it and build whatever you like.

## Features
- Text → image with ready-made styles (Anima, Pony V6 XL, SDXL, Qwen-Image 2.1)
- Image → image (variations, "next scene")
- Vietnamese → English prompt translation with a local [Ollama](https://ollama.com) model
- Image → prompt (vision model via Ollama, optional xAI key)
- Upscale / "beautify" pass (face & hand detail), optional image → video (Wan 2.1)
- Scene presets, history, projects

## Requirements
- Python 3.10+ (standard library only — no `pip install` needed)
- ComfyUI running at `http://127.0.0.1:8188`, with the custom nodes your chosen styles use
  (e.g. ComfyUI-GGUF for Qwen-Image GGUF, Impact Pack for face/hand detail)
- Ollama at `http://127.0.0.1:11434` (optional, for translation and vision)
- The model files named in `styles.json` / `config.json` — **these are examples; change them to the models you have**

## Run
```bash
python app.py
```
Open http://127.0.0.1:8765. On Windows you can double-click `start.bat`
(set `COMFYUI_DIR` if ComfyUI is not in `..\ComfyUI`).

To open it from another computer on your LAN, use `http://<PC-IP>:8765` (the server listens on `0.0.0.0`; allow port 8765 in the firewall).

## Configure
- `config.json` — ComfyUI / Ollama URLs, port, model names, upscale & beautify settings, optional `xai_api_key`
- `styles.json` — each style: engine, checkpoint/UNet, LoRAs, sampler, size, prompt prefix and negative
- `scenes.json` — scene presets shown in the UI
- `characters.json`, `recipes.json` — empty by default; add your own

## Notes
- Output images are saved by ComfyUI; the studio keeps its own copies in `output/` (ignored by git).
- Use it responsibly and follow the licenses of the models you load.

## License
MIT
