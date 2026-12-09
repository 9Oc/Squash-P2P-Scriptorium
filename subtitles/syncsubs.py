"""
version 1.05
Subtitle file-names should end with a . followed by the language tag.
For example: Juno.2007.AMZN.WEB.en-us.srt
Anything that comes before ".en-us" can be whatever you want.
If your .srt filenames do not end with a . followed by the language tag, then the synced files will not be alphabetically sorted and instead will have their filenames unchanged.

Dependencies:
pip install ffsubsync
ffmpeg https://ffmpeg.org/download.html
ffmpeg must be added to your PATH.
"""

import argparse
import logging
import os
import re
import sys
import time
from argparse import Namespace
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path

import numpy as np
from ffsubsync.aligners import FFTAligner, MaxScoreAligner
from ffsubsync.constants import SAMPLE_RATE
from ffsubsync.ffsubsync import (
    get_framerate_ratios_to_try,
    get_srt_pipe_maker,
    make_parser,
    make_reference_pipe,
)
from ffsubsync.generic_subtitles import GenericSubtitlesFile
from ffsubsync.sklearn_shim import Pipeline
from ffsubsync.subtitle_transformers import SubtitleScaler, SubtitleShifter

# ffsubsync logs a lot at INFO level; we print our own summary instead
logging.getLogger("ffsubsync").setLevel(logging.WARNING)

ALPHABETICAL_CODE_MAP = {
    "en-US": "american.en-US",
    "en-AU": "australian.en-AU",
    "en-GB": "british.en-GB",
    "en-CA": "canadian.en-CA",
    "sq": "albanian.sq",
    "eu": "basque.eu",
    "bn": "bengali.bn",
    "bs": "bosnian.bs",
    "bg": "bulgarian.bg",
    "zh-Hans": "chinese.simplified.zh-Hans",
    "yue-Hant": "chinese.traditional.cantonese.zh-Hant",
    "zh-Hant": "chinese.traditional.zh-Hant",
    "hr": "croatian.hr",
    "nl": "dutch.nl",
    "nl-BE": "dutch.nl-BE",
    "fi": "finnish.fi",
    "fr-FR": "french.parisian.fr-FR",
    "fr-CA": "french.quebec.fr-CA",
    "gl": "galacian.gl",
    "ka": "georgian.ka",
    "de": "german.de",
    "de-AT": "german.de-AT",
    "de-CH": "german.de-CH",
    "el": "greek.el",
    "is": "icelandic.is",
    "id": "indonesian.id",
    "ga": "irish.ga",
    "kn": "kannada.kn",
    "kk": "kazakh.kk",
    "ky": "kirghiz.ky",
    "lv": "latvian.lv",
    "lt": "lithuanian.lt",
    "lb": "luxembourgish.lb",
    "mk": "macedonian.mk",
    "ms": "malay.ms",
    "ml": "malayam.ml",
    "mr": "marathi.mr",
    "fa": "persian.fa",
    "pt-PT": "portuguese.iberian.pt-PT",
    "pt-BR": "portuguese.pt-BR",
    "sr": "serbian.sr",
    "es-ES": "spanish.castillian.es-ES",
    "es-419": "spanish.latin.es-419",
    "tl": "tagalog.tl",
    "cy": "welsh.cy",
}
ALPHABETICAL_CODE_MAP_LOWER = {k.lower(): v for k, v in ALPHABETICAL_CODE_MAP.items()}

AUDIO_EXTENSIONS = [
    ".ac3",
    ".ec3",
    ".eac3",
    ".aac",
    ".flac",
    ".wav",
    ".thd",
    ".dts",
    ".dtshd",
    ".dtsma",
    ".opus",
    ".ogg",
    ".dtshr",
    ".mlp",
    ".w64",
]


def make_box(title: str, lines: list[str]) -> str:
    content = [title] + lines
    width = max(len(line) for line in content)

    box = [
        f"┌{'─' * (width + 2)}┐",
        f"│ {title.ljust(width)} │",
        f"├{'─' * (width + 2)}┤",
    ]

    for line in lines:
        box.append(f"│ {line.ljust(width)} │")

    box.append(f"└{'─' * (width + 2)}┘")

    return "\n".join(box)


def get_alphabetical_lang_code(lang_code: str) -> str:
    if not lang_code:
        return lang_code
    base_code = lang_code.split("[")[0]  # remove [sdh], [cc], or [forced] for mapping
    mapped = ALPHABETICAL_CODE_MAP_LOWER.get(base_code.lower(), base_code)
    # re-append [sdh], [cc], or [forced] if present
    if "[" in lang_code:
        mapped += lang_code[lang_code.index("[") :]
    return mapped


def find_audio_file(directory: Path) -> Path:
    """
    Get the first audio file in the specified directory
    with an extension matching an extension in AUDIO_EXTENSIONS.
    """
    for ext in AUDIO_EXTENSIONS:
        files = list(directory.glob(f"*{ext}"))
        if files:
            return files[0].resolve()

    print(f"No audio file found in {directory} with extensions: {AUDIO_EXTENSIONS}")
    sys.exit(1)


def make_ffs_args(audio_file: Path, no_fix_framerate: bool = False, gss: bool = False) -> Namespace:
    """
    Build the same argparse.Namespace the `ffs` CLI would, so every ffsubsync
    setting has its normal default. Only the options this script exposes are overridden.
    """
    args = make_parser().parse_args([str(audio_file)])
    args.no_fix_framerate = no_fix_framerate
    args.gss = gss
    return args


def extract_reference_speech(args: Namespace) -> np.ndarray:
    """
    Reads the audio and extracts speech segments.
    Returns the speech array (one 0..1 value per 10ms) that every subtitle is aligned against.
    """
    reference_pipe = make_reference_pipe(args)
    reference_pipe.fit(args.reference)
    return reference_pipe.transform(args.reference)


def get_output_file(subtitle_file: Path, output_dir: Path) -> Path:
    filename = subtitle_file.stem
    parts = filename.split(".")
    lang_code = parts[-1] if len(parts) > 1 else None
    if not lang_code:
        return output_dir / f"{filename}.srt"

    new_file_name = filename.rsplit(".", 1)[0]
    new_file_name = re.sub(r"\.+", ".", new_file_name).strip(".")
    alphabetical_lang_code = get_alphabetical_lang_code(lang_code)
    ENGLISH_CODES = {
        "en",
        "american.en-US",
        "australian.en-AU",
        "british.en-GB",
        "canadian.en-CA",
        "en[sdh]",
        "american.en-US[sdh]",
        "australian.en-AU[sdh]",
        "british.en-GB[sdh]",
        "canadian.en-CA[sdh]",
        "en[forced]",
        "american.en-US[forced]",
        "australian.en-AU[forced]",
        "british.en-GB[forced]",
        "canadian.en-CA[forced]",
    }
    if alphabetical_lang_code in ENGLISH_CODES:
        alphabetical_lang_code = "_" + alphabetical_lang_code
    return output_dir / f"{new_file_name}.{alphabetical_lang_code}.srt"


def process_subtitle(
    reference_speech: np.ndarray,
    args: Namespace,
    subtitle_file: Path,
    output_dir: Path,
) -> str:
    """
    Sync and rename (if needed) one subtitle file against the already-extracted reference speech.
    This mirrors the per-subtitle part of ffsubsync's try_sync().
    """
    output_file = get_output_file(subtitle_file, output_dir)
    srtin = str(subtitle_file)

    try:
        # One pipeline per framerate ratio to try (1.0 first, then the common ratios).
        # When --gss is on, get_framerate_ratios_to_try() adds a None entry, which makes
        # the pipe maker return a callable that MaxScoreAligner runs golden-section search on.
        pipe_maker = get_srt_pipe_maker(args, srtin)
        srt_pipes = [pipe_maker(1.0)] + [pipe_maker(r) for r in get_framerate_ratios_to_try(args)]
        for pipe in srt_pipes:
            if not callable(pipe):
                pipe.fit(srtin)

        # The reference speech is only read here, never modified, so threads can share it
        (score, offset_samples), best_pipe = MaxScoreAligner(FFTAligner, srtin, SAMPLE_RATE, args.max_offset_seconds).fit_transform(
            reference_speech, srt_pipes
        )

        offset_seconds: float = offset_samples / float(SAMPLE_RATE) + args.apply_offset_seconds
        scale_step: SubtitleScaler = best_pipe.named_steps["scale"]

        out_subs: GenericSubtitlesFile = Pipeline([("shift", SubtitleShifter(offset_seconds))]).fit_transform(scale_step.subs_)
        if args.output_encoding != "same":
            out_subs = out_subs.set_encoding(args.output_encoding)
        out_subs.write_file(str(output_file))

        lines = [
            f"score: {score:.3f}",
            f"offset seconds: {offset_seconds:.3f}",
            f"framerate scale factor: {scale_step.scale_factor:.3f}",
        ]
        return make_box(subtitle_file.name, lines)
    except Exception as e:
        return f"Failed: {subtitle_file.name} ({type(e).__name__}: {e})"


def parse_args() -> Namespace:
    parser = argparse.ArgumentParser(description="Sync subtitles to a reference audio file using ffsubsync.")
    parser.add_argument("subs_path", help="Directory containing the subtitles to sync or a single subtitle file")
    parser.add_argument(
        "--no-framerate", action="store_true", help="Tells ffsubsync to assume the framerate of the subtitle is already correct"
    )
    parser.add_argument(
        "--gss",
        action="store_true",
        help="Enables the gss option in ffsubsync resulting in many more framerate and offset values being tried during syncing",
    )
    parser.add_argument("--audio", type=str, default=None, help="Optional audio file to sync to")
    parser.add_argument(
        "--max-workers",
        type=int,
        default=None,
        help="Maximum number of parallel subtitle syncs (default: CPU thread count (max 4))\n"
        "Note that each additional subtitle processed has diminishing returns for total runtime",
    )
    return parser.parse_args()


def main() -> None:
    args = parse_args()

    subs_path = Path(args.subs_path).resolve()
    if not subs_path.exists():
        print(f"Error - Directory not found: {subs_path}")
        sys.exit(1)

    if args.audio:
        audio_file = Path(args.audio)
    else:
        if subs_path.is_dir():
            audio_file = find_audio_file(subs_path.parent)
        else:
            audio_file = find_audio_file(subs_path.parent.parent)

    if not audio_file.exists():
        print(f"Error - Audio file not found: {audio_file}")
        sys.exit(1)

    synced_dir = subs_path / "synced" if subs_path.is_dir() else subs_path.parent / "synced"

    if subs_path.is_file():
        srt_files = [subs_path]
    else:
        srt_files = list(subs_path.glob("*.srt"))
    if not srt_files:
        print(f"No .srt files found in {subs_path}")
        sys.exit(1)
    synced_dir.mkdir(exist_ok=True)

    print(f"Using audio to sync: {audio_file.name}")
    print(f"Found {len(srt_files)} subtitles in {subs_path}")

    start = time.perf_counter()
    print("Reading audio and extracting speech segments...")
    ffs_args = make_ffs_args(audio_file, args.no_framerate, args.gss)
    reference_speech = extract_reference_speech(ffs_args)
    print(f"Speech extraction took {time.perf_counter() - start:.3f} seconds\n")

    cores = os.cpu_count() or 4
    workers = max(1, min(cores // 2, 4)) if args.max_workers is None else args.max_workers
    print(f"Syncing in parallel (max workers = {workers})...\n")
    with ThreadPoolExecutor(max_workers=workers) as executor:
        futures = [executor.submit(process_subtitle, reference_speech, ffs_args, s, synced_dir) for s in srt_files]

        for future in as_completed(futures):
            print(future.result())
    end = time.perf_counter()
    print(f"Total time elapsed: {end - start:.3f} seconds")
    print("\nAll tasks complete.")


if __name__ == "__main__":
    main()
