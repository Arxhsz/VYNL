# VYNL host audio tests

These tests compile on the Mac and do not require the ESP32 board:

```sh
c++ -std=c++17 -Wall -Wextra -Werror -Isrc test/host/pcm_test.cpp -o /tmp/vynl-pcm-test
/tmp/vynl-pcm-test
c++ -std=c++17 -Wall -Wextra -Werror -Isrc test/host/audio_processing_test.cpp -o /tmp/vynl-audio-processing-test
/tmp/vynl-audio-processing-test
python_receiver/.venv/bin/python -m unittest discover -s python_receiver -v
```

They cover the packed LE24 decode, signed boundaries, unity and attenuated gain,
saturation reporting, channel independence, sine-wave dynamic range, digital
silence, packet parsing, reorder/loss/restart behavior, bounded buffering, and
clock-drift estimation.
