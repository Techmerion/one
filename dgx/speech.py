"""Speech for the AI worker: voice notes to text (STT_BACKENDS) and released text to speech (TTS_BACKENDS).

Like the text backends, a later backend or model is used only when an earlier one FAILS; cloud endpoints are fixed
here.

  STT_BACKENDS  openrouter  OpenRouter /audio/transcriptions, models tried in STT_OPENROUTER_MODELS order (the
                            voice agent's choice: Microsoft MAI-Transcribe for Greek, then ElevenLabs Scribe, then
                            Google; OpenAI's models have no zero-retention endpoint on OpenRouter, so they are left
                            out). The audio is first normalised to 16 kHz mono WAV with ffmpeg. Zero retention is asked
                            per request; also switch on zero retention for the whole OpenRouter account.
                local       an OpenAI-compatible Whisper server on loopback (STT_URL), e.g. faster-whisper: free, no
                            cloud at all, for when the DGX or another local box is on.
  TTS_BACKENDS  elevenlabs  ElevenLabs text-to-speech in a person's cloned voice (ELEVENLABS_VOICE_ID). Needs
                            VOICE_RIGHTS_CONFIRMED=true: that person's written consent to the clone.
                openrouter  ElevenLabs through OpenRouter /audio/speech with one of its stock voices
                            (OPENROUTER_TTS_VOICE, OPENROUTER_TTS_MODEL), zero retention required. No clone, so no
                            consent is needed.
                local       an OpenAI-compatible speech server on loopback (TTS_URL); treated as a cloned voice.
"""

import base64
import os
import re
import shutil
import subprocess
import httpx
from .backends import BackendFailed, _secret, provider_policy, openrouter_base
from .contracts import local_endpoint

STT_NAMES = {"openrouter", "local"}
TTS_NAMES = {"elevenlabs", "openrouter", "local"}
CLONED = {"elevenlabs", "local"}  # backends that speak in a real person's voice
STT_MODELS = "microsoft/mai-transcribe-1.5,elevenlabs/scribe-v2,google/chirp-3"
TTS_MODEL = "elevenlabs/eleven-v4"
STOCK_VOICES = {
    "george",
    "sarah",
    "adam",
    "alice",
    "bella",
    "bill",
    "brian",
    "callum",
    "charlie",
    "chris",
    "daniel",
    "eric",
    "harry",
    "jessica",
    "laura",
    "liam",
    "lily",
    "matilda",
    "river",
    "roger",
    "will",
}
ELEVENLABS = "https://api.elevenlabs.io/v1"
MAX_AUDIO = 25 * 1024 * 1024
MAX_SPEECH_TEXT = 2500  # about three minutes of speech; longer replies stay text only
# Said the way an accountant says it. The voices read ΦΠΑ in English letters, so it came back from transcription as
# "FBI". ΑΦΜ, ΕΦΚΑ, ΕΝΦΙΑ and ΑΠΔ came back right as written. Only the audio changes; the text shown stays as approved.
SPOKEN = [(re.compile(r"(?<!\w)(?:ΦΠΑ|Φ\.Π\.Α\.)(?!\w)"), "Φι Πι Α")]


def spoken(text):
    for pattern, said in SPOKEN:
        text = pattern.sub(said, text)
    return text


def _names(variable, allowed):
    names = [n.strip() for n in os.getenv(variable, "").split(",") if n.strip()]
    if set(names) - allowed or len(set(names)) != len(names):
        raise ValueError(variable + " must list distinct backends from: " + ", ".join(sorted(allowed)))
    return names


def stt_backends():
    names = _names("STT_BACKENDS", STT_NAMES)
    if not names and os.getenv("STT_URL"):
        names = ["local"]  # the DGX setup before STT_BACKENDS existed
    return names


def tts_backends():
    names = _names("TTS_BACKENDS", TTS_NAMES)
    if not names and os.getenv("TTS_URL"):
        names = ["local"]
    if set(names) & CLONED and os.getenv("VOICE_RIGHTS_CONFIRMED") != "true":
        raise ValueError(
            "Speaking in a person's voice needs their written consent (VOICE_RIGHTS_CONFIRMED=true)"
        )
    return names


def _wav(path, temp):
    """16 kHz mono WAV, as the Voice Agent sends; an already small WAV/MP3 goes as is when ffmpeg is missing."""
    ffmpeg = shutil.which("ffmpeg")
    if not ffmpeg:
        fmt = path.suffix.lower().lstrip(".")
        if fmt in {"wav", "mp3"}:
            return path, fmt
        raise BackendFailed("ffmpeg is missing")
    target = temp / "speech-16k.wav"
    try:
        subprocess.run(
            [
                ffmpeg,
                "-nostdin",
                "-hide_banner",
                "-loglevel",
                "error",
                "-y",
                "-i",
                str(path),
                "-vn",
                "-ac",
                "1",
                "-ar",
                "16000",
                "-t",
                "1200",
                str(target),
            ],
            check=True,
            timeout=180,
            capture_output=True,
        )
    except (subprocess.SubprocessError, OSError) as error:
        raise BackendFailed("audio could not be read") from error
    return target, "wav"


def _openrouter_stt(path, mime, temp, lost=None):
    audio, fmt = _wav(path, temp)
    data = audio.read_bytes()
    if not data or len(data) > MAX_AUDIO:
        raise BackendFailed("audio empty or too long")
    base = openrouter_base()
    key = _secret("OPENROUTER_KEY_FILE")
    encoded = base64.b64encode(data).decode()
    models = [m.strip() for m in os.getenv("STT_OPENROUTER_MODELS", STT_MODELS).split(",") if m.strip()]
    failures = []
    with httpx.Client(timeout=240, follow_redirects=False, trust_env=False) as client:
        for model in models:
            if (
                lost is not None and lost.is_set()
            ):  # each model waits up to four minutes: none after a lost job
                raise RuntimeError("Job lost; no speech request")
            body = {
                "model": model,
                "input_audio": {"data": encoded, "format": fmt},
                "language": "el",
                "temperature": 0,
                "provider": provider_policy("OPENROUTER_STT_PROVIDERS"),
            }
            try:
                response = client.post(
                    base + "/audio/transcriptions", json=body, headers={"Authorization": "Bearer " + key}
                )
                response.raise_for_status()
                payload = response.json()
                text = payload.get("text")
                served_provider = payload.get("provider") or response.headers.get("x-openrouter-provider")
            except (httpx.HTTPError, ValueError, AttributeError):
                failures.append(model)
                continue
            if isinstance(text, str) and text.strip():
                label = "openrouter:" + model
                if served_provider:
                    label += "@" + str(served_provider)
                return text.strip(), label
            failures.append(model)
    raise BackendFailed("no transcription model answered: " + ", ".join(failures))


def _local_stt(path, mime, temp, lost=None):  # one request: `lost` is checked before it
    url = local_endpoint(os.environ["STT_URL"])
    try:
        with (
            path.open("rb") as f,
            httpx.Client(timeout=240, follow_redirects=False, trust_env=False) as client,
        ):
            response = client.post(
                url + "/v1/audio/transcriptions",
                files={"file": (path.name, f, mime)},
                data={"model": os.environ["STT_MODEL"], "language": "el"},
            )
            response.raise_for_status()
            text = response.json()["text"]
    except (httpx.HTTPError, KeyError, ValueError, TypeError) as error:
        raise BackendFailed("local speech server failed") from error
    return str(text).strip(), "local:" + os.environ["STT_MODEL"]


def _elevenlabs_tts(text, temp):
    voice = os.environ.get("ELEVENLABS_VOICE_ID", "")
    if not voice.isalnum():
        raise BackendFailed("ELEVENLABS_VOICE_ID is not set")
    params = {"output_format": "mp3_44100_128"}
    if os.getenv("ELEVENLABS_ZERO_RETENTION") == "true":
        params["enable_logging"] = "false"  # zero retention; ElevenLabs allows it on enterprise plans only
    model = os.getenv("ELEVENLABS_MODEL", "eleven_multilingual_v2")
    target = temp / "voice.mp3"
    try:
        with httpx.Client(timeout=120, follow_redirects=False, trust_env=False) as client:
            with client.stream(
                "POST",
                f"{ELEVENLABS}/text-to-speech/{voice}",
                params=params,
                headers={"xi-api-key": _secret("ELEVENLABS_KEY_FILE"), "Accept": "audio/mpeg"},
                json={"text": text, "model_id": model, "language_code": "el"},
            ) as response:
                response.raise_for_status()
                total = 0
                with target.open("wb") as out:
                    for chunk in response.iter_bytes(64 * 1024):
                        total += len(chunk)
                        if total > MAX_AUDIO:
                            raise BackendFailed("speech too long")
                        out.write(chunk)
    except httpx.HTTPError as error:
        raise BackendFailed("ElevenLabs failed") from error
    if not target.exists() or target.stat().st_size == 0:
        raise BackendFailed("ElevenLabs returned no audio")
    return target, "audio/mpeg", "elevenlabs:" + model


def _openrouter_tts(text, temp):
    voice = os.getenv("OPENROUTER_TTS_VOICE", "daniel")
    if voice not in STOCK_VOICES:
        raise BackendFailed("OPENROUTER_TTS_VOICE is not one of OpenRouter's stock voices")
    model = os.getenv("OPENROUTER_TTS_MODEL", TTS_MODEL)
    base = openrouter_base()
    body = {
        "model": model,
        "input": text,
        "voice": voice,
        "response_format": "mp3",
        "provider": provider_policy("OPENROUTER_TTS_PROVIDERS"),
    }
    target = temp / "voice.mp3"
    served_provider = ""
    try:
        with httpx.Client(timeout=120, follow_redirects=False, trust_env=False) as client:
            with client.stream(
                "POST",
                base + "/audio/speech",
                json=body,
                headers={"Authorization": "Bearer " + _secret("OPENROUTER_KEY_FILE")},
            ) as response:
                response.raise_for_status()
                if not response.headers.get("content-type", "").startswith("audio/"):
                    raise BackendFailed("OpenRouter answered without audio")
                served_provider = response.headers.get("x-openrouter-provider", "")
                total = 0
                with target.open("wb") as out:
                    for chunk in response.iter_bytes(64 * 1024):
                        total += len(chunk)
                        if total > MAX_AUDIO:
                            raise BackendFailed("speech too long")
                        out.write(chunk)
    except httpx.HTTPError as error:
        raise BackendFailed("OpenRouter speech failed") from error
    if not target.exists() or target.stat().st_size == 0:
        raise BackendFailed("OpenRouter returned no audio")
    label = f"openrouter:{model}:{voice}"
    if served_provider:
        label += "@" + str(served_provider)
    return target, "audio/mpeg", label


def _local_tts(text, temp):
    url = local_endpoint(os.environ["TTS_URL"])
    try:
        with httpx.Client(timeout=240, follow_redirects=False, trust_env=False) as client:
            response = client.post(
                url + "/v1/audio/speech",
                json={
                    "model": os.environ["TTS_MODEL"],
                    "voice": os.environ["TTS_VOICE"],
                    "input": text,
                    "response_format": "wav",
                },
            )
            response.raise_for_status()
    except httpx.HTTPError as error:
        raise BackendFailed("local speech server failed") from error
    target = temp / "voice.wav"
    target.write_bytes(response.content)
    return target, "audio/wav", "local:" + os.environ["TTS_MODEL"]


def transcribe(path, mime, temp, lost=None):
    """Returns (text, label); raises when every backend failed, so the job fails and nothing is published. A job `lost`
    (its heartbeat refused) sends nothing more."""
    failures = []
    for name in stt_backends():
        if lost is not None and lost.is_set():
            raise RuntimeError("Job lost; no speech request")
        try:
            return {"openrouter": _openrouter_stt, "local": _local_stt}[name](path, mime, temp, lost)
        except (BackendFailed, KeyError) as error:
            failures.append(f"{name}: {error}")
    raise RuntimeError("No transcription backend answered (" + "; ".join(failures) + ")")


def speak(text, temp, lost=None):
    """Returns (file, mime, label) for an approved text; a job `lost` (its heartbeat refused) sends nothing more."""
    text = (text or "").strip()
    if not text or len(text) > MAX_SPEECH_TEXT:
        raise ValueError("Text empty or too long to speak")
    text = spoken(text)
    failures = []
    for name in tts_backends():
        if lost is not None and lost.is_set():
            raise RuntimeError("Job lost; no speech request")
        try:
            return {"elevenlabs": _elevenlabs_tts, "openrouter": _openrouter_tts, "local": _local_tts}[name](
                text, temp
            )
        except (BackendFailed, KeyError) as error:
            failures.append(f"{name}: {error}")
    raise RuntimeError("No speech backend answered (" + "; ".join(failures) + ")")
