# golden-gate

A Raspberry Pi bridge that puts Wi-Fi and Bluetooth devices onto the home LAN. Each device gets an adapter. The bridge exposes all of them through one web UI and API, so any computer on the home network can use them without joining the device's own network or pairing with it.

First adapter: **Fujifilm Instax SHARE SP-2** (print from any device on home Wi-Fi).

**Credits:** SP-2 protocol reference from *instax-api* by James Sutton (MIT, https://github.com/jpwsutton/instax_api). Reimplemented clean-room; no instax-api code is bundled.

See [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md).
