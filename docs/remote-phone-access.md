# Remote access from your phone

Use Tailscale plus a local TLS gateway to reach the Syna web UI from your
phone anywhere. The phone connects over Tailscale to the laptop's Tailscale
IP. No router ports are opened and Syna stays bound to localhost.

Do not enable `tailscale funnel`. This setup is tailnet-only.

## Why not MagicDNS?

On some Android phones, enabling Tailscale's **Use Tailscale DNS** setting
breaks system DNS and disconnects other apps. This setup therefore avoids
MagicDNS entirely: the phone uses the laptop's Tailscale IP address directly
and disables Tailscale DNS. Normal DNS and internet traffic stay on the
phone's own connection.

## Architecture

1. Syna listens on `127.0.0.1:8000` only.
2. Tailscale Serve forwards raw TCP port `443` on the tailnet to
   `127.0.0.1:8443`, with the original Tailscale source address in a PROXY
   protocol v2 header.
3. The local TLS gateway started by Syna listens on `127.0.0.1:8443`. It
   accepts a connection only when that source address is the phone's Tailscale
   IP, then terminates HTTPS with a certificate signed by a local Syna CA and
   forwards the connection to Syna.
4. Syna pins Host, Origin, and CORS to `https://<laptop-tailscale-ip>` and keeps
   the per-process session token on API calls and WebSockets.

## Security model

- **Confidentiality and integrity:** Tailscale encrypts traffic between the
  registered phone and laptop with WireGuard. The local gateway also serves
  HTTPS with a certificate trusted only after you install the Syna CA on the
  phone. Nothing is bound to Wi-Fi or the public internet.
- **Authentication:** The gateway allows only the phone's Tailscale source IP.
  The server accepts the remote origin only over HTTPS and still requires the
  per-process Syna token. Protect the Tailscale account with MFA.
- **Availability:** The phone needs Tailscale connected to reach the laptop,
  but no VPN toggling is needed. Only tailnet traffic uses Tailscale.
- **No public exposure:** Tailscale Funnel is not used, and the setup script
  stops if Funnel is enabled.

## One-time setup on the laptop

1. Install Tailscale on the laptop and sign in:

   ```powershell
   winget install --id Tailscale.Tailscale -e
   tailscale up
   ```

2. From this repository, run the setup script. It generates a local CA and
   server certificate, records the allowed phone address, and configures
   Tailscale Serve:

   ```powershell
   uv run python scripts/setup_remote_access.py --phone <phone-device-name>
   ```

   If the tailnet has one phone, `--phone` can be omitted. The phone must
   already be registered in Tailscale. The script prints the laptop's
   Tailscale IP and the path to `remote-access/ca.crt`.

3. Start Syna:

   ```powershell
   uv run syna
   ```

   Keep the laptop awake and online. `tailscale serve --bg` is persistent
   across reboots; start Syna at login with Task Scheduler if desired.

## One-time setup on the phone

1. Keep Tailscale connected. In the Tailscale app, open your profile menu ->
   **DNS settings**, and turn **Use Tailscale DNS** off. Keep the VPN on.
   Do not enable an exit node. Leave "Block connections without VPN" off.
2. Copy `remote-access/ca.crt` to the phone from the laptop and install it as
   a trusted CA certificate:
   - **Android:** Settings -> Security -> Encryption & credentials -> Install
     a certificate -> CA certificate.
   - **iOS:** install the profile, then enable full trust in Settings ->
     General -> About -> Certificate Trust Settings.
3. Open `https://<laptop-tailscale-ip>/` and bookmark it. The certificate is
   issued for the Tailscale IP, so no domain name is needed.

If an app complains about any VPN on Android, add it to Tailscale's
**App-based split tunneling** exclusion list. Its traffic and DNS then bypass
Tailscale completely. Instagram, Syncthing, and normal browsing use the
phone's own connection by default.

## Launching and walking away

Double-click `scripts/serve-syna.cmd` or the desktop shortcut **Serve Syna to
my private network** (`scripts/serve-syna.ps1`). The launcher:

- waits for Tailscale to be connected;
- re-arms Tailscale Serve on port 443 for `127.0.0.1:8443`;
- starts Syna in the foreground and prints the local and phone URLs.

On this laptop the Windows power plan is set to do nothing when the lid closes
while plugged in, sleep and hibernate timeouts are disabled on AC, and Wi-Fi
stays at maximum performance on AC. Battery settings still sleep normally.
After restarting, double-click the shortcut, confirm the URLs are printed,
then close the lid. Keep the laptop plugged in when walking away, since the
battery will still drain while the lid is closed.

## Operating notes

- To inspect the published route and confirm Funnel is off:

  ```powershell
  tailscale serve status
  tailscale funnel status
  ```

- Certificate files live in `remote-access/` (ignored by git). The CA private
  key is local and never leaves the laptop. If the phone's Tailscale address
  changes, run the setup script again.
- To remove remote access, delete the `SYNA_REMOTE_*` keys from `.env`, run
  `tailscale serve reset`, and remove the CA certificate from the phone.
- Never combine remote access with `syna --unleashed`.
