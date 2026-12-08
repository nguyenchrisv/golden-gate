# Deploying golden-gate to the Pi

Richard deploys from onyx-ops. Agents can't reach the LAN.

## Host (already done, 2026-11)
- Raspberry Pi 3 Model B, hostname `golden-gate`, Debian 13 (trixie), Python 3.13.
- `eth0`: DHCP reservation 10.0.0.24, the **only** default route.
- `wlan0`: onboard, not on any home network. NetworkManager manages it, but nothing autoconnects.

## Install or update
On the Pi, from a checkout of `main`:
```sh
git clone https://github.com/nguyenchrisv/golden-gate ~/golden-gate   # first time
cd ~/golden-gate && git pull
sudo deploy/setup.sh
```
`setup.sh` is idempotent:
- installs `python3-venv`, `bluez` and `network-manager`
- creates the `golden-gate` system user (group `bluetooth`; no NetworkManager rights)
- installs the app into `/opt/golden-gate/venv`
- creates `/etc/golden-gate/{devices.toml,secrets.env}` from the examples **only if they don't exist yet**
- installs `golden-gate-wifi.socket`: a root helper that brings `golden-gate-<device>` profiles up or down on `wlan0`, and nothing else (it replaces the earlier polkit rule, which it removes)
- installs and restarts `golden-gate.service`

It finishes by printing the default route, which must be on `eth0`.

The running code is the copy pip installed into the venv. `/opt/golden-gate/app` is only a reference copy of what was deployed, so edit the repo and redeploy, never the files under `/opt`.

The API listens on `10.0.0.24:8080` (eth0) only, so it's never reachable from a device network while `wlan0` is joined. If the reservation changes, update `host` in `devices.toml`.

## Configure a device
- `sudoedit /etc/golden-gate/devices.toml`: uncomment the device block and set its SSID.
- `sudoedit /etc/golden-gate/secrets.env`: set secrets, such as `INSTAX_PIN`, if they aren't the defaults.
- `sudo systemctl restart golden-gate`

## How the wlan0 link works
For each job the core asks the Wi-Fi helper (`golden-gate-wifi.socket`, root, connectable only by the `golden-gate` group) to create a NetworkManager profile, `golden-gate-<device id>`, bound to `wlan0` with:
- `ipv4.never-default yes`
- IPv6 disabled
- DNS ignored
- autoconnect off

The helper builds every nmcli command itself and accepts only "up" or "down" for a device id, so the service can never touch `eth0` or any other profile. NetworkManager's polkit rights can't be limited to one interface, which is why the service has none. It joins the AP, runs the job queue, then leaves. So the device network is never a route, never resolves names, and is only up while a job runs. Bluetooth is the stock `bluetooth.service` (BlueZ on `hci0`).

An older manual profile, `instax-sp2`, may exist from bring-up testing. It also has autoconnect off and `never-default`, and the service doesn't use it.

## Check
```sh
systemctl status golden-gate
curl -s http://golden-gate:8080/api/devices
ip route                 # one default route, via eth0
nmcli -t con show --active
systemctl status golden-gate-wifi.socket
sudo -u golden-gate nmcli -t general permissions | grep settings.modify.system   # must be no
```

## Human gates
The first real print is Christopher's. Every print needs explicit confirmation in the API and UI.
