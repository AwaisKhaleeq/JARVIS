"""
voice — JARVIS speech I/O, fully local.

  audio.py      SoundPeats C30 / Bluetooth device detection, mic stream, playback
  wake_word.py  "hey jarvis" detection with OpenWakeWord
  stt.py        speech-to-text with faster-whisper (base.en)
  tts.py        text-to-speech with Piper (deep male voice)
  pipeline.py   background thread tying it together: wake word / push-to-talk
                -> record -> transcribe -> Brain -> speak sentence by sentence

Heavy libraries are imported lazily inside each class so that JARVIS still
starts in text-only mode if any voice dependency is missing.
"""
