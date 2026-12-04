"""Анализ доступных форматов видео и выбор лучшего качества.

Логика перенесена из старого ``youtube.py``:
  * приоритетный список format_id (148 → 160) для YouTube;
  * отдельные video-only и audio-only потоки + готовые комбинированные;
  * fallback-списки, если выбранный формат внезапно недоступен.
"""

from __future__ import annotations

from dataclasses import dataclass, field

# Порядок «от лучшего к худшему» — как в исходном скрипте.
VIDEO_FORMAT_PRIORITY = [
    "401", "400", "337", "315", "313", "308", "303", "299", "248", "137",
    "136", "247", "135", "244", "134", "243", "133", "242", "160", "278",
]
AUDIO_FORMAT_PRIORITY = ["774", "258", "256", "140", "139", "251", "250", "249"]

# Запасные варианты, если основной формат не скачивается.
FALLBACK_VIDEO = ["303", "299", "248", "247", "136", "135", "134", "133"]
FALLBACK_AUDIO = ["251", "250", "249", "140", "139"]


@dataclass
class VideoFormat:
    format_id: str
    height: int = 0
    fps: float = 0
    ext: str = ""
    filesize: int = 0
    codec: str = ""
    language: str = ""          # для цельных потоков (HLS): дорожка внутри файла
    is_original: bool = False

    @property
    def label(self) -> str:
        fps = f"{int(self.fps)}fps " if self.fps and self.fps > 30 else ""
        base = f"{self.height}p {fps}({self.ext})".replace("  ", " ")
        if self.language:
            base += f" [{self.language}]"
        return base


@dataclass
class AudioFormat:
    format_id: str
    abr: float = 0
    ext: str = ""
    filesize: int = 0
    codec: str = ""
    language: str = ""        # "ru", "en-US", ...
    is_original: bool = False  # помечено yt-dlp как original / default

    @property
    def label(self) -> str:
        base = f"{int(self.abr) if self.abr else '?'} kbps ({self.ext})"
        if self.language:
            base += f" [{self.language}]"
        return base


@dataclass
class VideoInfo:
    url: str
    video_id: str = ""
    title: str = ""
    uploader: str = ""
    duration: int = 0
    video_formats: list[VideoFormat] = field(default_factory=list)
    audio_formats: list[AudioFormat] = field(default_factory=list)
    combined_formats: list[VideoFormat] = field(default_factory=list)
    error: str = ""

    @property
    def best_video(self) -> VideoFormat | None:
        return self.video_formats[0] if self.video_formats else None

    @property
    def best_audio(self) -> AudioFormat | None:
        return self.audio_formats[0] if self.audio_formats else None

    @property
    def ok(self) -> bool:
        return bool(self.video_formats or self.combined_formats) and not self.error


def _size(fmt: dict) -> int:
    return int(fmt.get("filesize") or fmt.get("filesize_approx") or 0)


def analyze(info: dict, url: str = "") -> VideoInfo:
    """Превращает info-dict yt-dlp в структурированный результат анализа."""
    if not isinstance(info, dict):
        return VideoInfo(url=url, error="yt-dlp не вернул данные о видео")
    result = VideoInfo(
        url=url or info.get("webpage_url", ""),
        video_id=str(info.get("id") or ""),
        title=str(info.get("title") or "Без названия"),
        uploader=str(info.get("uploader") or info.get("channel") or ""),
        duration=int(info.get("duration") or 0),
    )

    videos: list[tuple[int, VideoFormat]] = []
    audios: list[tuple[int, AudioFormat]] = []
    combined: list[VideoFormat] = []

    for fmt in info.get("formats") or []:
        fid = str(fmt.get("format_id") or "")
        # В JSON кодек может быть None (OK отдаёт так) — это НЕ "none"
        raw_v = fmt.get("vcodec")
        raw_a = fmt.get("acodec")
        vcodec = str(raw_v) if raw_v is not None else ""
        acodec = str(raw_a) if raw_a is not None else ""
        height = int(fmt.get("height") or 0)

        has_video = bool(vcodec) and vcodec != "none"
        has_audio = bool(acodec) and acodec != "none"
        # Кодек неизвестен (None/""): OK и подобные отдают готовый mp4/HLS,
        # в котором уже есть и видео, и звук — считаем такой формат цельным.
        codec_unknown = not vcodec and not acodec
        if codec_unknown:
            has_video = has_audio = True

        if fmt.get("ext") in ("mhtml", "none") or not (has_video or has_audio):
            continue

        if has_video and not has_audio and height:
            # storyboard-превью тоже являются видео без звука — они не нужны
            if fid == "sb0" or (fmt.get("rows") and fmt.get("columns")):
                continue
            prio = VIDEO_FORMAT_PRIORITY.index(fid) if fid in VIDEO_FORMAT_PRIORITY else 999
            videos.append((prio, VideoFormat(
                format_id=fid,
                height=height,
                fps=float(fmt.get("fps") or 0),
                ext=fmt.get("ext") or "",
                filesize=_size(fmt),
                codec=str(vcodec),
            )))
        elif has_audio and not has_video:
            abr = float(fmt.get("abr") or fmt.get("tbr") or 0)
            if not abr:
                continue
            prio = AUDIO_FORMAT_PRIORITY.index(fid) if fid in AUDIO_FORMAT_PRIORITY else 999
            lang = str(fmt.get("language") or "").lower()
            # yt-dlp помечает оригинальную дорожку полем format_note
            note = str(fmt.get("format_note") or "").lower()
            is_original = "original" in note or "default" in note
            audios.append((prio, AudioFormat(
                format_id=fid,
                abr=abr,
                ext=fmt.get("ext") or "",
                filesize=_size(fmt),
                codec=str(acodec),
                language=lang,
                is_original=is_original,
            )))
        elif has_video and has_audio and (height >= 360 or codec_unknown):
            # Цельный поток: либо нормальное разрешение, либо кодек неизвестен
            # (OK/HLS — разрешение может отсутствовать или быть < 360)
            c_lang = str(fmt.get("language") or "").lower()
            c_note = str(fmt.get("format_note") or "").lower()
            combined.append(VideoFormat(
                format_id=fid,
                height=height,
                fps=float(fmt.get("fps") or 0),
                ext=fmt.get("ext") or "",
                filesize=_size(fmt),
                codec=str(vcodec),
                language=c_lang,
                is_original="original" in c_note or "default" in c_note,
            ))

    videos.sort(key=lambda t: (t[0], -t[1].height))

    def _audio_lang_rank(af: AudioFormat) -> int:
        """0 — русский, 1 — оригинальная дорожка, 2 — прочие."""
        if af.language.startswith("ru"):
            return 0
        if af.is_original:
            return 1
        return 2

    # Сначала язык (русский важнее), потом качество: битрейт, затем приоритет
    audios.sort(key=lambda t: (_audio_lang_rank(t[1]), -t[1].abr, t[0]))
    def _combined_rank(f: VideoFormat) -> int:
        if f.language.startswith("ru"):
            return 0
        if f.is_original:
            return 1
        return 2

    # Сначала язык (русский), потом разрешение и fps
    combined.sort(key=lambda f: (_combined_rank(f), -f.height, -f.fps))

    # Без дублей высоты: достаточно лучшего варианта на каждое разрешение.
    seen_heights: set[int] = set()
    for _, vf in videos:
        if vf.height in seen_heights:
            continue
        seen_heights.add(vf.height)
        result.video_formats.append(vf)

    seen_audio: set[str] = set()
    for _, af in audios:
        if af.format_id in seen_audio:
            continue
        seen_audio.add(af.format_id)
        result.audio_formats.append(af)

    result.video_formats = result.video_formats[:6]
    result.audio_formats = result.audio_formats[:3]
    result.combined_formats = combined[:3]

    if not result.video_formats and not combined and not result.audio_formats:
        result.error = "Не удалось найти доступные форматы (возможно, требуется авторизация)"
    return result
