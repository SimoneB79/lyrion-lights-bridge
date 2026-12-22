# lyrion-lights-bridge

Audio-reactive lights for **Lyrion Music Server** (LMS): the bridge reads the audio
Lyrion is playing, analyzes it in real time — plus a whole-song beat grid — and drives
two outputs:

- a **DMX moving head** over UDP → ESP32 → DMX512, with music profiles
  (firmware in [testa-luci-dmx-ESP32](https://github.com/SimoneB79/testa-luci-dmx-ESP32));
- a **WLED strip** over UDP realtime (in my setup: the fireplace lights).

No microphone, no Home Assistant automations: the audio comes straight from Lyrion,
so the lights follow exactly what is playing, on any player.

```
Lyrion → virtual player "LED Fuoco" (Squeezebox protocol) → own stream → ffmpeg
   → PCM 22 kHz mono → FFT, Hann window (16 bands, 50–10000 Hz)
   → hits, tempo (BPM), predicted beat, bar
   → profiles (Auto, Rhythm, Party) or effects (Fire, Spectrum, Intensity, Wave,
     Beats, Colors from sound) → DRGB over UDP :21324 → WLED
   → head profiles (Auto, Party, Rhythm, Strong, Mood, Laser) → 22 DMX channels
     over UDP :21326 (HDM1) → ESP32 → DMX512 → moving head
```

Two things make it different from the usual sound-to-light script:

1. **It plays nothing, it only listens.** It presents itself to Lyrion as a real player
   (virtual squeezelite), opens its own stream of whatever the chosen player is playing,
   and follows that song's position — so a Chromecast-based player works fine.
2. **The beat is predicted, not detected late.** The tempo is locked from the hit history
   (dynamic-programming phase fit, same family as librosa), the light fires on the
   *expected* beat, and real hits only confirm the phase. For the Follow mode the whole
   song is analyzed in background with numpy (beat grid, cached per song id):
   F 0.85 agreement with librosa over 24 real tracks, 0.90 beats-on-hit on the 22 songs
   where the grid is used.

## Outputs

| Output | Enabled by | What you get |
|---|---|---|
| WLED strip | `WLED_HOST` | 3 rhythm profiles (Auto, Rhythm, Party) + 6 audio effects: Fire, Spectrum, Intensity, Wave, Beats, Colors-from-sound |
| Moving head | `HEAD_HOST` | music profiles: **Auto** (Party when on-tempo, Mood otherwise), **Party**, **Rhythm**, **Strong** (explicitly unrestrained strobes — photosensitivity warning), **Mood**, **Laser**, **Manual** (per-channel sliders in HA) |

Effect previews (rendered frames, `docs/previews/`):

Fire | Beats
---|---
![Fire](docs/previews/Fuoco.png) | ![Beats](docs/previews/Battiti.png)

## Home Assistant

Everything is exposed via MQTT discovery (minimal MQTT 3.1.1 client built in, retained
states, auto-reconnect): device **LED Fuoco** (Music master switch, Sync switch, Player
select, Effect select, light delay, mirror, level/status sensors) and device **Testa
Luci** (head switch, effect select, per-channel manual sliders 1–16/22, reset button).
Nothing is sent to MQTT/Lyrion/WLED on first start: switches come up off and states are
restored from the broker.

## Why a virtual player

In Lyrion `stream.mp3?player=<id>` is the player's one and only audio socket: opening
it instead of the player steals its audio and the music stops after 70–90 s. The bridge
instead registers as a player ("LED Fuoco", MAC `02:…` locally administered) with its
own stream and a playback clock, so Lyrion keeps every real player untouched.

## Follow mode (why not a Lyrion sync group)

Chromecast players (CastBridge) misbehave in Lyrion sync groups. So `SYNC_MODE=follow`
(the default) works differently: the bridge asks Lyrion what the chosen player is
playing, and plays the **same file from Lyrion** on the virtual player at the player's
position. Syncing never sends commands to the followed player, and the player's music
never stutters. The position Lyrion reports for CastBridge players is not a proper
clock (it sawtooths back ~0.5–0.7 s every ~60 s), so for those (matched by
`CAST_PLAYER_PREFIXES`, default `cc:cc:`) the bridge follows its own clock, slews
small corrections, and only trusts jumps confirmed by two consistent readings.

## Run

```bash
cp .env.example .env       # edit: LMS_URL, MQTT_HOST, WLED_HOST, HEAD_HOST...
docker compose up -d --build
```

Diagnostic mode, without MQTT or any light:

```bash
python3 bridge.py --probe 10                      # 10 s of the virtual player alone
python3 bridge.py --probe 10 --player "Living"    # follow a player for 10 s
python3 bridge.py --probe 8 --probe-file song.mp3 # analyze a file
```

Prints loudness, low/mid/high, spectral centroid, an ASCII spectrum, recognized tempo
(BPM), rhythm confidence and beats per second. Add `--wled` to actually send frames.

## Configuration

All configuration is environment variables (see [`.env.example`](.env.example) for the
full list with comments). The defaults in `wledbridge/config.py` are a real LAN
example — set your own hosts in `.env`.

| Variable | Meaning |
|---|---|
| `LMS_URL` | Lyrion server (JSON-RPC + stream host) |
| `MQTT_HOST`, `MQTT_BASE`, `DISCOVERY_PREFIX` | Home Assistant connection (empty host = no MQTT) |
| `WLED_HOST`, `WLED_UDP_PORT`, `LED_COUNT`, `FPS` | WLED output |
| `HEAD_HOST`, `HEAD_UDP_PORT`, `HEAD_CHANNELS` | moving head output (empty host = off) |
| `PLAYER_NAME`, `PLAYER_MAC` | how the bridge presents itself to Lyrion |
| `SYNC_MODE` | `follow` (default) or `lyrion` sync group |
| `CAST_PLAYER_PREFIXES` | MAC prefixes of players followed on the bridge clock |
| `PLAYER_DELAY_MS` | fixed light delay, tuned by ear (also an HA number entity) |
| `DEFAULT_EFFECT`, `SYNC_DEFAULT`, `LOG_LEVEL` | startup state |

## Tests

```bash
PYTHONPATH=.:tests python3 -m unittest discover -s tests -p 'test_*.py'
```

223 tests (end-to-end against a fake LMS and MQTT broker, DSP on synthetic drum loops,
regression suites named after the day they locked in a fix). `tests/test_grid.py`
needs numpy and skips without it. Don't run two suites in parallel: the real-time
virtual-player tests interfere with each other.

## How it's built

| File | Role |
|---|---|
| `bridge.py` | startup, threads (Lyrion polling, Follow mode), 25 fps rendering, `--probe` |
| `wledbridge/slimproto.py` | virtual player: Squeezebox protocol, playback clock, STAT sync |
| `wledbridge/follow.py` | Follow mode: reads the song file from Lyrion and plays it at the player's position |
| `wledbridge/lms.py` | Lyrion JSON-RPC client |
| `wledbridge/dsp.py` | FFT, 16 bands, AGC, hits, tempo, predicted beat, bar |
| `wledbridge/grid.py` | whole-song beat grid (numpy, dynamic programming), cached per song id |
| `wledbridge/effects.py` | rhythm profiles + audio effects for the strip |
| `wledbridge/head.py` | moving head: from beats to the 22 DMX channels, UDP packet for the ESP32 |
| `wledbridge/wled.py` | DRGB realtime UDP packets |
| `wledbridge/mqtt.py` | minimal MQTT 3.1.1 client (auto-reconnect) |
| `wledbridge/ha.py` | MQTT discovery, retained states, commands |
| `wledbridge/render.py` | samples → features → effect → frame pipeline |
| `wledbridge/audio.py` | file → ffmpeg → PCM in memory (`--probe`) |

Design notes: pure Python DSP (no pip dependencies except optional numpy — MQTT, FFT,
filters and DMX are implemented here); 22 kHz sampling so hi-hats are visible (up to
10 kHz); band amplitude uses the sum of magnitudes so a tone's level doesn't depend on
bin alignment; two hit measures (spectral flux for tempo, a fast path on the last 40 ms
hop for kick/snare in the effects); early frames are never dropped (render clock and
audio clock are reconciled, not synced).

## Tools

`tools/` has the offline instruments used to tune and validate the rhythm engine:
`misura_ritmo.py` (per-song beat/strobe diagnostics), `valida_griglia.py`
(grid vs real-time engine vs librosa over a track list), `render_png.py` (effect
preview frames), `brani_validazione.txt` (validation track list).

## License

[MIT](LICENSE)
