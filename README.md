# Supernote Viewer

A portable, local Windows **Web-UI** application for viewing **Supernote Manta (`.note`)** notebooks directly in your browser—**no batch PDF conversion needed**.

## Highlights

- **Zero Duplicate PDFs**: Renders `.note` pages directly in memory using `supernotelib`.
- **Choose Any Folder**: Pick your local/synced `Note` folder using the native Windows Explorer folder picker or paste any path; switch between multiple saved folders anytime.
- **Direct Supernote Manta USB (MTP) Support**: Connect your Supernote Manta via USB, click **Scan USB Devices** in the **Manta USB** tab, browse its folders, and open `.note` files straight from the device.
- **Works on Both Desktop & Laptop**:
  - **Portable Setup**: Zero hardcoded paths—copy or `git clone` the folder to any Windows PC and double-click `start.bat` (auto-creates `.venv` with `uv` or `python -m venv`).
  - **LAN Access**: Run `start_lan.bat` on your desktop (where your notes or USB Manta are connected) and open the printed LAN URL (`http://<desktop-ip>:8765`) from your laptop browser on the same Wi-Fi!
- **Full Viewer Feature Set**:
  - Single-page & Continuous Scroll views
  - Zoom (`+`, `-`, `Ctrl + Mouse Wheel`), Fit Width, Fit Page, and click-and-drag pan
  - Page Thumbnails sidebar
  - Supernote **Headings (Titles)** with cropped previews of your handwritten titles
  - Supernote **Keywords / Tags** & clickable **Links** (internal page jumps & web links)
  - Live **Layer Toggles** (`MAINLAYER`, `LAYER1..3`, `BGLAYER`)
  - **Recognized Text** viewer & search (for Real-Time Recognition notebooks) + folder-wide deep search
  - **Dark & Light Theme** + Paper Tone filters (`Normal`, `Warm`, `Night Invert`)
  - **Drag-and-Drop** `.note` upload from anywhere
  - **On-Demand Export**: Export the current page as PNG or the full notebook as PDF whenever needed

---

## Quick Start (Desktop or Laptop)

### Prerequisites
- Windows 10/11
- Python 3.10+ (or [`uv`](https://docs.astral.sh/uv/))

### Run Locally
1. Double-click **`start.bat`** (or run `start.bat --folder "D:\Path\To\Note"`).
2. On first run, it automatically creates `.venv` and installs dependencies from `requirements.txt`.
3. Your browser opens `http://127.0.0.1:8765`.

### Share Across Your Laptop & Desktop (LAN Mode)
1. On the machine holding your notes or connected to your Supernote Manta, double-click **`start_lan.bat`**.
2. Open the printed **LAN URL** (e.g., `http://192.168.1.50:8765`) in the browser on your other computer.
   - *Tip*: If Windows Firewall prompts, allow access on your Private network.

---

## Opening Files Directly from Your Supernote Manta (USB)

1. Plug your Supernote Manta into your Windows PC using a USB-C cable (ensure the device screen is unlocked if MTP storage is hidden).
2. Open the **Manta USB** tab in the left sidebar and click **Scan USB Devices (Supernote Manta)**.
3. Click your Manta device, browse to your `Note/` folder, and click any `.note` file to view it immediately.
4. Check **Force re-copy from Manta on open** whenever you want to pull newly updated edits of a previously opened note.

---

## Keyboard Shortcuts

| Key | Action |
| --- | --- |
| `←` / `→` or `PageUp` / `PageDown` | Previous / Next page |
| `+` / `-` or `Ctrl + Wheel` | Zoom in / out |
| `W` | Fit Width |
| `F` | Fit Page |
| `D` | Toggle Dark / Light theme |
| `/` | Focus folder filter / search |

---

## AI Text Extraction & Summarization (Local-First + Optional Cloud Fallback)

The **AI** tab defaults to **Local Only (100% Offline)**, with an optional **Cloud Fallback** if no local model is running:

### Option A: 100% Local & Offline (Default)
1. Install and start **[Ollama](https://ollama.com)** (or **LM Studio / llama.cpp** local server on `http://127.0.0.1:1234`).
2. Pull a local vision model for handwriting extraction & summarization (recommended for 8 GB VRAM GPUs):
   ```powershell
   ollama pull qwen2.5vl:7b
   ```
   *(Alternatives: `ollama pull gemma3:4b` or `ollama pull llama3.2-vision`)*

### Option B: Optional Cloud AI Fallback (API Key — Auto Model Detection)
1. Click **Settings** in the **AI** tab and set **AI Mode** to **Local First, Cloud Fallback** (or **Cloud API**).
2. Choose an AI provider (**Google Gemini**, **OpenAI**, **Anthropic Claude**, **xAI (Grok)**, **Mistral AI**, **OpenRouter**, or **Custom HTTPS OpenAI-Compatible**), paste your API key, and leave Model on **Auto (Detect from API Key)**—the app automatically queries your provider's live Models API and picks the best available model linked to your key (or lets you choose any discovered model from the dropdown).
3. Your API key is stored locally on your PC in **`secrets.local.json`** (which is explicitly excluded from GitHub via `.gitignore` along with `config.local.json`, `*.local.json`, and `secrets.*`) and is never sent back to the browser UI.

### Running Extraction & Summarization
- Choose **Current Page**, **Page Range**, or **All Pages**.
- Click **Extract Handwriting Text** to transcribe handwritten pages (cached in `.cache/ai/` and also displayed in the **Text** tab).
- Click **Summarize** to generate **Key Takeaways**, **Action Items & Tasks**, **Detailed Notes**, or a **Custom Prompt** summary, and copy or download as `.md`.

---

## Clean Exit

Click the **Exit** button in the top-right corner of the Web UI to cleanly shut down the local server and automatically close the Command Prompt window.
