# Remote access from your phone

Use [Tailscale](https://tailscale.com/) and Tailscale Serve to reach the Syna
web UI from your phone anywhere. Tailscale creates a private WireGuard network
between your own devices. This setup opens no router ports, never binds Syna to
a LAN interface, and never enables the public Tailscale Funnel.

## Security model

- **Confidentiality:** Syna keeps listening on `127.0.0.1:8000` only. Nothing is
  reachable on your Wi-Fi network or the public internet. Tailscale Serve
  terminates HTTPS with a real certificate, and Tailscale encrypts traffic
  between your phone and laptop with WireGuard keys. Each device is registered
  to your tailnet once.
- **Authentication and integrity:** Syna requires the request to carry the
  owner's Tailscale identity (`Tailscale-User-Login`). Tailscale Serve removes
  client-supplied copies of that header and injects the authenticated tailnet
  user, so a shared device or another tailnet user is refused even if they can
  reach the URL. The Host and WebSocket Origin checks are pinned to the exact
  tailnet hostname, and the existing per-process Syna token still protects API
  calls and WebSockets.
- **Availability:** Only your registered tailnet devices can reach the URL.
  Tailscale uses direct peer-to-peer connections when possible and its
  encrypted relays otherwise, so the same private URL works on Wi-Fi and mobile
  data.
- **Public exposure:** Do not enable `tailscale funnel`. Funnel is public and
  bypasses the private network. The setup script refuses to continue if Funnel
  is enabled.
- **Identity:** Protect the Tailscale account with a strong password and MFA.
  Access is tied to that account and to the device keys registered to your
  tailnet.

## One-time setup on the laptop

1. Install Tailscale on the laptop and sign in:

   ```powershell
   winget install --id Tailscale.Tailscale -e
   tailscale up
   ```

2. Make sure MagicDNS and HTTPS certificates are enabled in the Tailscale admin
   console. `tailscale serve` prompts with a link if they are not.

3. From this repository, run the setup script:

   ```powershell
   uv run python scripts/setup_remote_access.py
   ```

   The script reads your MagicDNS name and login from `tailscale status`, writes
   `SYNA_REMOTE_URL` and `SYNA_REMOTE_OWNER` to `.env`, and configures a
   persistent Tailscale Serve listener:

   ```powershell
   tailscale serve --bg --https=443 http://127.0.0.1:8000
   ```

4. Start the server:

   ```powershell
   uv run syna
   ```

   Leave the laptop awake and online to use the UI from the phone.

## One-time setup on the phone

1. Install Tailscale from your app store and sign in with the same account.
2. Keep Tailscale connected without toggling it before every visit:
   - **Android:** open system Settings -> Network & internet -> VPN -> set
     Tailscale as the Always-on VPN. Leave "Block connections without VPN" off.
     That option is not needed for security here and would make normal traffic
     wait when Tailscale is reconnecting.
   - **iOS:** in the Tailscale app, enable VPN On Demand and choose Always for
     both Wi-Fi and cellular/Ethernet.
3. Do not configure an exit node. With the default split routing, Tailscale
   only carries traffic to your tailnet devices; your DNS and normal internet
   traffic keep using the phone's own connection. Instagram, Syncthing, and
   other apps keep using their normal connection and are not routed through the
   laptop.
4. If an app has trouble with any VPN on Android, add it to Tailscale's
   **App-based split tunneling** exclusion list. Excluded apps bypass
   Tailscale completely.
5. Open the `https://<your-laptop>.<your-tailnet>.ts.net` URL printed by the
   setup script.

Tailscale connects over Wi-Fi or mobile data, so the same private URL works
away from home without port forwarding or a public endpoint. It reconnects on
its own when you move between networks.

## Operating notes

- `tailscale serve --bg` survives Tailscale restarts and reboots. Syna itself
  must be running (`uv run syna`); you can start it from Windows Task Scheduler
  at logon if you want it available automatically.
- To check what is published:

  ```powershell
  tailscale serve status
  tailscale funnel status
  ```

  Funnel status should report no public configuration. To remove remote access,
  delete `SYNA_REMOTE_URL` and `SYNA_REMOTE_OWNER` from `.env` and run
  `tailscale serve reset`.
- Never combine remote access with `syna --unleashed`: remote clients would get
  direct access to the host instead of the sandboxed pod.
