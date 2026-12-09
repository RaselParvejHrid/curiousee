# Setup Manual — Installing `curiousee` on a New PC

Follow these steps to set up `curiousee` from scratch on a new Windows PC.

## 1. Install System Prerequisites

1. **Git**: Install Git for Windows and verify `git --version` in your terminal.
2. **FFmpeg**: Install FFmpeg (`ffmpeg.exe`), add its `bin` folder to your Windows `PATH`, or note its full executable path for `config.json`. Verify with `ffmpeg -version`.
3. **Python & `uv`**: Install `uv` (which can also provision the required Python version automatically). Verify with `uv --version`.

## 2. Clone the Repository

Open a terminal in your target coding directory (for example `D:\coding`) and clone the repository:

```bash
git clone https://github.com/RaselParvejHrid/curiousee.git
cd curiousee
```

## 3. Create the Python Environment & Install Dependencies

Initialize/sync the environment using `uv` and the committed `uv.lock` / `pyproject.toml`:

```bash
uv sync
```

## 4. Configure Secrets

Copy `secrets.example.json` to `secrets.json` (do not commit `secrets.json` to Git):

```bash
copy secrets.example.json secrets.json
```

Edit `secrets.json` and fill in your Cloudflare credentials:

```json
{
  "cloudflare_account_id": "your-actual-cloudflare-account-id",
  "cloudflare_api_token": "your-actual-cloudflare-api-token"
}
```

## 5. Review `config.json` and `script.txt`

- Check `config.json` to confirm `tts.voice` is set to a valid Kokoro voice (not `"CONFIGURE_FROM_KOKORO_IMPLEMENTATION"`), `ffmpeg.executable` is valid (`"ffmpeg"` if on `PATH` or the full path to `ffmpeg.exe`), and output/subtitle/animation settings match your preferences.
- Prepare or update `script.txt` with your `TITLE:` and segment blocks.

## 6. Run a Test Generation

Run the pipeline via `uv`:

```bash
uv run genvid
```

On the first run, Kokoro will download/initialize its model files locally and generate artifacts under `output/`.