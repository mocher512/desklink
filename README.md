# DeskLink

Zunifikowany, wieloplatformowy (**Windows + Linux**) następca **WinLink + LNXLink** dostarczany jako gotowa, samodzielna paczka bez konieczności instalowania Pythona, LibreHardwareMonitor ani osobnego HyperHDR.

## Najważniejsze możliwości

- **Jedna baza kodu (Windows + Linux)** z pełną kompatybilnością wsteczną MQTT/Home Assistant (na Windows domyślny namespace `winlink/{slug}` — zero zmian w istniejących kartach i automatyzacjach; na Linux `desklink/{slug}` lub konfigurowalny).
- **Zero-overhead dla nieużywanych modułów:**
  - Wbudowane `LibreHardwareMonitorLib.dll` (Windows) oraz natywne `hwmon` / `intel-rapl` / `drm` (Linux) ładują się **wyłącznie wtedy**, gdy użytkownik włączy co najmniej jeden zaawansowany czujnik — i aktywują tylko potrzebne podsystemy.
  - Wbudowany **HyperHDR (MIT)** (`ambilight_enabled: false` domyślnie) nie uruchamia się wcale (0% CPU, 0 MB RAM), dopóki nie zostanie włączony.
- **Wybór parametrów + „Sprawdź dostępne parametry”:** w oknie Ustawień (oraz `--probe-sensors`) możesz zeskanować sprzęt, podejrzeć wartości na żywo i zaznaczyć dokładnie te sensory, które mają trafiać do Home Assistant.
- **Powiadomienia i dźwięki z Home Assistant:** MQTT `{PREFIX}/cmd/notify` (toast systemowy, opcjonalny baner na ekranie + wbudowane presety dźwięków `chime`/`alarm`/`beep`/`ding` lub własny plik/URL) oraz `{PREFIX}/cmd/play_sound`.
- **Zdalny Touchpad + Klawiatura** w przeglądarce (port `8765`, gesty 1/2 palce, przeciąganie).
- **Sterowanie ekranami i dźwiękiem:** jasność (WMI + DDC/CI VCP + kalibracja 2 ekranów + klawisze Fn + mostek TV OLED), głośność, media, Audio Keep-Alive, wygaszanie, blokada, uśpienie, hibernacja, Keep-Awake.
- **Zintegrowany Ambilight (HyperHDR):** zarządzany sidecar + JSON-RPC `:8090` + automatyczne gaszenie LED przy wygaszeniu ekranu/uśpieniu + sterowanie z zasobnika i HA.

## Powiadomienia z Home Assistant (przykłady)

Wyślij zwykły tekst albo JSON na topic `<prefix>/cmd/notify` (np. `winlink/vivobook/cmd/notify`):

```yaml
action: mqtt.publish
data:
  topic: winlink/vivobook/cmd/notify
  payload: >-
    {"title": "Pralka", "message": "Pranie zakończone!", "sound": "chime", "popup": true, "duration": 10}
```

Odtworzenie samego dźwięku (`beep`, `chime`, `alarm`, `ding`, ścieżka lokalna lub URL):

```yaml
action: mqtt.publish
data:
  topic: winlink/vivobook/cmd/play_sound
  payload: "alarm"
```

## Uruchomienie ze źródeł (dev)

```bash
python3 -m venv .venv
source .venv/bin/activate  # lub .venv\Scripts\activate na Windows
pip install -e ".[linux]"  # lub ".[windows]"
python -m desklink --probe-sensors
python -m desklink
```

## Budowanie samodzielnej paczki (`--onedir`)

```bash
python build/fetch_vendors.py --platform windows  # lub linux
pyinstaller build/desklink.spec
```
