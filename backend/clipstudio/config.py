"""Application configuration.

Two layers:
- ``Env``: process-level settings from environment variables (CLIPSTUDIO_*). Fixed at startup.
- ``UserSettings``: user-editable settings persisted as JSON in the app home. Editable from the UI.
"""

from __future__ import annotations

import json
import os
import threading
from enum import Enum
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, Field, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

REPO_ROOT = Path(__file__).resolve().parents[2]


class Env(BaseSettings):
    model_config = SettingsConfigDict(env_prefix="CLIPSTUDIO_", env_file=".env", extra="ignore")

    home: Path = REPO_ROOT / "data"
    host: str = "127.0.0.1"
    port: int = 8765
    log_level: str = "INFO"
    # Allow model downloads from Hugging Face. Off by default: we only use cached models.
    allow_model_downloads: bool = False
    # Where posting logins are kept: "auto" = the macOS Keychain, "file" = a private file (tests, other systems).
    secret_store: Literal["auto", "file"] = "auto"
    frontend_dist: Path = REPO_ROOT / "frontend" / "dist"


class Mode(str, Enum):
    low = "low"
    balanced = "balanced"
    high = "high"


AspectRatio = Literal["9:16", "1:1", "16:9"]
Layout = Literal["auto", "center", "blur", "split", "stream", "game43"]
DurationPreset = Literal["15-30", "30-45", "45-60", "60-90", "30-60"]

DURATION_RANGES: dict[str, tuple[float, float]] = {
    "15-30": (15.0, 30.0),
    "30-45": (30.0, 45.0),
    "45-60": (45.0, 60.0),
    "60-90": (60.0, 90.0),
    "30-60": (30.0, 60.0),
}


class ScoringWeights(BaseModel):
    hook: float = 25
    context: float = 20
    emotion: float = 15
    value: float = 15
    story: float = 10
    visual: float = 10
    audio: float = 5

    def normalised(self) -> dict[str, float]:
        d = self.model_dump()
        total = sum(d.values()) or 1.0
        return {k: v / total for k, v in d.items()}


class ScoreThresholds(BaseModel):
    excellent: float = 85
    strong: float = 70
    review: float = 55


class ActionWeightsModel(BaseModel):
    """How much each signal counts when finding gameplay/action moments (normalised automatically)."""

    audio: float = Field(30, ge=0, le=100)  # gunshots, explosions, impacts
    motion: float = Field(30, ge=0, le=100)  # fast on-screen action
    reaction: float = Field(25, ge=0, le=100)  # streamer shouting / laughing / reaction phrases
    hud: float = Field(15, ge=0, le=100)  # kill feed / HUD flashes (top-right corner)


ContentType = Literal["auto", "talk", "gameplay"]


class PolishModel(BaseModel):
    """Retention polish (Phase 4A). Every field can be changed per project, per clip or via a recipe."""

    jumpcut: Literal["off", "light", "normal", "tight"] = "light"  # remove quiet pauses (never gameplay sound)
    fillers: bool = True  # cut um / uh (when jump cuts are on)
    zoom: Literal["off", "subtle", "punchy"] = "subtle"  # punch-in zooms
    emphasis: bool = True  # keyword emphasis in captions
    emoji: bool = False
    progress: Literal["off", "top", "bottom"] = "off"
    hook_style: Literal["box", "dark", "yellow", "banner", "bold", "outline"] = "box"
    cold_open: bool = False  # show the strongest 2–3 s first as a teaser
    profanity: Literal["off", "beep", "mute"] = "off"
    denoise: Literal["off", "light", "strong"] = "off"


POLISH_FIELDS = tuple(PolishModel.model_fields)


class UserSettings(BaseModel):
    mode: Mode = Mode.low
    # Where sources, renders and temp files live. Can be an external SSD.
    work_dir: str = ""
    # Working folders used before this one (set by the app): videos made there stay there and are still found.
    past_work_dirs: list[str] = []
    transcription_model: str = "mlx-community/parakeet-tdt-0.6b-v2"
    transcription_chunk_seconds: int = 120
    output_height: Literal[720, 1080] = 720
    aspect_ratio: AspectRatio = "9:16"
    layout: Layout = "auto"
    caption_preset: str = "bold"
    duration_preset: DurationPreset = "30-60"
    max_clips: int = Field(default=12, ge=1, le=30)
    min_score: float = Field(default=45, ge=0, le=100)
    auto_render: bool = True
    keep_intermediates: bool = False
    normalise_audio: bool = True
    qa_check: bool = True  # quality check of every finished render (sound level, frozen/black picture, flashing)
    max_download_height: Literal[720, 1080] = 1080
    min_free_gb: float = Field(default=1.5, ge=0.2)
    # Downloads: "smart" fetches audio first, then only the video sections clips need (much less
    # disk); falls back to a full download automatically. "full" downloads the whole video.
    download_strategy: Literal["smart", "full"] = "smart"
    use_heatmap: bool = True  # YouTube "Most replayed" data as an extra ranking signal
    use_creator_subtitles: bool = False  # skip transcription when the uploader's own subtitles exist
    # Finishing defaults (each can be changed per project / clip; campaigns can forbid music/SFX)
    music_default: Literal["none", "auto"] = "auto"  # auto = pick from your music library (if any)
    sfx_default: bool = True
    blur_burned_default: Literal["auto", "off"] = "auto"
    hook_overlay_default: bool = True
    voice_enhance: bool = True
    polish: PolishModel = PolishModel()
    # Framing: what Auto does without a big face. "fill" crops to fill the 9:16 frame (immersive);
    # "blur" shows the whole frame with blurred bars. Auto can also detect a streamer's webcam.
    auto_fallback: Literal["fill", "blur"] = "fill"
    auto_stream: bool = True
    follow_action: bool = True  # fill crops drift towards where the motion is (no faces needed)
    # What kind of videos: talk (podcasts, interviews) = speech-driven; gameplay (streams, games,
    # sports) = action-driven + speech; auto decides from how much is said.
    content_type: ContentType = "auto"
    action_weights: ActionWeightsModel = ActionWeightsModel()
    weights: ScoringWeights = ScoringWeights()
    thresholds: ScoreThresholds = ScoreThresholds()
    # Clip-selection funnel (picking/). "rules" runs today's pipeline unchanged; "claude" builds a
    # shortlist of cards and waits for Claude Desktop (through the connector) to judge them.
    picker: Literal["rules", "claude"] = "rules"
    director_mode: Literal["auto", "cards", "full"] = "auto"  # how Claude reads a video
    cards_per_video: int = Field(default=25, ge=12, le=40)
    exploration_cards: int = Field(default=2, ge=0, le=5)  # deliberate lower-ranked cards
    max_feedback_rounds: int = Field(default=2, ge=0, le=3)
    lease_minutes: int = Field(default=30, ge=5, le=120)  # how long one chat holds a video
    shadow_candidates: bool = True  # record every moment (with features) even in rules mode
    learn: bool = True  # record clip events (approve, trim, delete, post) for learning
    # optional index passes (phase 4; each skipped silently when its model is missing)
    index_text: bool = False
    index_audio_events: bool = False
    index_embeddings: bool = False
    index_chat: bool = False
    # Automatic posting (publish/)
    publish_parallel: int = Field(default=2, ge=1, le=3)  # uploads at the same time
    publish_daily_cap: int = Field(default=10, ge=1, le=50)  # most clips a channel gets in one day
    # Optional local LLM (Ollama). Off by default; the app works fully without it.
    llm_enabled: bool = False
    llm_url: str = "http://127.0.0.1:11434"
    llm_model: str = "qwen2.5:1.5b"

    @field_validator("work_dir")
    @classmethod
    def _expand(cls, v: str) -> str:
        return str(Path(v).expanduser()) if v else v

    @field_validator("llm_url")
    @classmethod
    def _local_only(cls, v: str) -> str:
        # Privacy: the LLM endpoint must be on this machine.
        from urllib.parse import urlparse

        host = urlparse(v).hostname or ""
        if host not in {"127.0.0.1", "localhost", "::1"}:
            raise ValueError("LLM URL must point to localhost (privacy: no remote processing)")
        return v


MODE_PRESETS: dict[Mode, dict] = {
    Mode.low: {"output_height": 720, "transcription_chunk_seconds": 120, "llm_enabled": False, "face_tracking": True, "x264_preset": None},
    Mode.balanced: {"output_height": 720, "transcription_chunk_seconds": 180, "face_tracking": True, "x264_preset": "veryfast"},
    Mode.high: {"output_height": 1080, "transcription_chunk_seconds": 240, "face_tracking": True, "x264_preset": "medium"},
}


class SettingsStore:
    """Thread-safe JSON-backed store for UserSettings."""

    def __init__(self, path: Path):
        self.path = path
        self._lock = threading.Lock()
        self._settings = self._load()

    def _load(self) -> UserSettings:
        if self.path.exists():
            try:
                return UserSettings.model_validate_json(self.path.read_text())
            except Exception:  # corrupt file: keep a backup, fall back to defaults
                self.path.rename(self.path.with_suffix(".corrupt.json"))
        return UserSettings()

    def get(self) -> UserSettings:
        with self._lock:
            return self._settings.model_copy(deep=True)

    def update(self, patch: dict) -> UserSettings:
        with self._lock:
            merged = self._settings.model_dump() | patch
            new = UserSettings.model_validate(merged)
            tmp = self.path.with_suffix(".tmp")
            tmp.write_text(json.dumps(new.model_dump(mode="json"), indent=2))
            os.replace(tmp, self.path)
            self._settings = new
            return new.model_copy(deep=True)


class Paths:
    """Resolves all on-disk locations. Everything the app writes lives under app home or work dir."""

    def __init__(self, env: Env, settings: SettingsStore):
        self.env = env
        self.settings = settings
        self.home = env.home
        self.home.mkdir(parents=True, exist_ok=True)

    @property
    def db(self) -> Path:
        return self.home / "clipstudio.db"

    @property
    def logs(self) -> Path:
        p = self.home / "logs"
        p.mkdir(exist_ok=True)
        return p

    @property
    def work(self) -> Path:
        wd = self.settings.get().work_dir
        p = Path(wd) if wd else self.home / "work"
        p.mkdir(parents=True, exist_ok=True)
        return p

    def work_roots(self) -> list[Path]:
        """The working folder in use, then the ones used before it (newest first), then the built-in one."""
        past = [Path(p) for p in reversed(self.settings.get().past_work_dirs)]
        return list(dict.fromkeys([self.work, *past, self.home / "work"]))

    def find_project_dir(self, project_id: str) -> Path:
        """Where a project's files are (nothing is created). A video stays in the working folder it was made in,
        so changing the folder doesn't lose its transcript or clips."""
        dirs = [root / "projects" / project_id for root in self.work_roots()]
        for d in dirs:
            if (d / "transcript.json").is_file():
                return d
        for d in dirs:
            if d.is_dir() and any(d.iterdir()):
                return d
        return dirs[0]

    def project_dir(self, project_id: str) -> Path:
        p = self.find_project_dir(project_id)
        p.mkdir(parents=True, exist_ok=True)
        return p

    def temp_dir(self, project_id: str) -> Path:
        p = self.project_dir(project_id) / "tmp"
        p.mkdir(exist_ok=True)
        return p

    @property
    def models(self) -> Path:
        """Downloaded model files (the game character detector)."""
        return self.home / "models"

    @property
    def downloads(self) -> Path:
        p = self.work / "downloads"
        p.mkdir(parents=True, exist_ok=True)
        return p

    @property
    def uploads(self) -> Path:
        p = self.work / "uploads"
        p.mkdir(parents=True, exist_ok=True)
        return p

    @property
    def cache(self) -> Path:
        p = self.work / "cache"
        p.mkdir(parents=True, exist_ok=True)
        return p

    @property
    def library(self) -> Path:
        p = self.work / "library"
        p.mkdir(parents=True, exist_ok=True)
        return p

    @property
    def campaigns(self) -> Path:
        p = self.work / "campaigns"
        p.mkdir(parents=True, exist_ok=True)
        return p

    @property
    def assets(self) -> Path:
        return Path(__file__).parent / "assets"
