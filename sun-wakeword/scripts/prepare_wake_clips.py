"""Features from the reviewed wake clips (scripts/wake_clips.py): hard negatives and live positives.

  «ложное»  → precomputed_features/negative_fa/training
  «да»      → precomputed_features/positive_live/training

TRAINING ONLY; the held-out fifth of the clips stays for `wake_clips.py score`. The trigger is at the END
of a clip, so both sources are trained with truncation_strategy: truncate_start (train_v2.sh adds them to
the config by itself) — with "random" the model would mostly see the seconds before the trigger.
Rebuilt from scratch on every run. Run inside the project .venv.
"""
import shutil
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import prepare_v2 as p  # noqa: E402  (sets micro-wake-word path + patches)
import wake_clips  # noqa: E402

from mmap_ninja.ragged import RaggedMmap  # noqa: E402
from microwakeword.audio.augmentation import Augmentation  # noqa: E402
from microwakeword.audio.clips import Clips  # noqa: E402
from microwakeword.audio.spectrograms import SpectrogramGeneration  # noqa: E402

REPEAT = 4   # few clips: several augmented passes over each


def build(name: str, wavs: list[Path]):
    out = p.ROOT / "precomputed_features" / name
    shutil.rmtree(out, ignore_errors=True)
    if not wavs:
        print(f"SKIP {name}: no reviewed clips")
        return
    with tempfile.TemporaryDirectory() as tmp:
        for w in wavs:
            shutil.copy(w, tmp)
        clips = Clips(input_directory=tmp, file_pattern="*.wav", max_clip_duration_s=None,
                      remove_silence=False, random_split_seed=None)
        # Gentler than for the synthetic positives: these are already real room recordings.
        augmenter = Augmentation(
            augmentation_duration_s=3.2,
            augmentation_probabilities={
                "SevenBandParametricEQ": 0.15, "TanhDistortion": 0.05, "PitchShift": 0.1,
                "BandStopFilter": 0.05, "AddColorNoise": 0.15, "AddBackgroundNoise": 0.4, "Gain": 1.0, "RIR": 0.0,
            },
            impulse_paths=[],
            background_paths=p.existing_wav_dirs([p.SBER_WAV, p.OPENSTT_WAV, p.SBER_WAV_ARCHIVE,
                                                  p.OPENSTT_WAV_ARCHIVE, p.BG_MUSIC_WAV, p.BG_SPEECH_EXTRA_WAV]),
            background_min_snr_db=5, background_max_snr_db=20, min_jitter_s=0.0, max_jitter_s=0.2)
        sg = SpectrogramGeneration(clips=clips, augmenter=augmenter, slide_frames=10, step_ms=10)
        (out / "training").mkdir(parents=True)
        RaggedMmap.from_generator(out_dir=str(out / "training" / f"{name}_mmap"),
                                  sample_generator=sg.spectrogram_generator(split=None, repeat=REPEAT),
                                  batch_size=100, verbose=True)
    print(f"{name}: {len(wavs)} clips -> {out}")


if __name__ == "__main__":
    build("negative_fa", wake_clips.labelled("false", held=False))
    build("positive_live", wake_clips.labelled("true", held=False))
