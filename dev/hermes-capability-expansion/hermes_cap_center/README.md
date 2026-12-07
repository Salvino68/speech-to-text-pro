# HERMES Capability Center

DEV-Dashboard für den HERMES Pilot (Shadow-Modus).

## Deployment

```bash
cd /home/andreas
git clone https://github.com/salvino68/speech-to-text-pro hermes-capability-center
cd hermes-capability-center
git checkout claude/remote-control-g356qt
python3 dev/hermes-capability-expansion/hermes_cap_center/server.py 100.108.47.99 9090
```

Tailscale URL: http://100.108.47.99:9090/

## Als Dienst einrichten

```bash
cp dev/hermes-capability-expansion/hermes_cap_center/hermes-capability-center.service \
   /etc/systemd/system/
systemctl daemon-reload
systemctl enable --now hermes-capability-center
```

## Sicherheit

- Bindet ausschließlich an Tailscale-IP 100.108.47.99:9090
- Shadow-Modus aktiv (HERMES_SHADOW_MODE=1)
- Keine Schreibzugriffe ohne ausdrückliche MC-Freigabe
- Keine Produktiv-Aktivierung von Fähigkeiten
