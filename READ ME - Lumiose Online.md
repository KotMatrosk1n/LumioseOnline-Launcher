# Lumiose Online for ZA Recomp v0.1.38.6 (Windows)

## Title screen crash fix

A game lookup can return no entry just after the title screen. The launcher now handles that case and prepares updated game code on the first start after upgrading.

## Install or update

- New installation: extract the complete **ZA Recomp** folder into a writable
  location and open **Lumiose Online.exe**. Supply your own Pokemon Legends:
  Z-A game files, update 2.0.2 and DLC. Normal bundled mod setup is included.
- Upgrading from v0.1.38.4 or earlier: close the game and launcher, then extract
  the complete archive over the existing installation and merge folders. Leave
  your saves, settings, locally generated game code and installed mod data in place.
- Future full launcher updates are available through **Update now** when GitHub
  has a newer Windows archive.
- Keep the preparation window open until any required compatibility preparation
  finishes. Saved customized bindings remain; Restore default controls in
  Settings > Controls adopts the documented layout.

## Upgrade repair

The Windows Launcher checks the installed game library at startup. When its
version or CPU target differs, the Launcher rebuilds it and reuses the result on
later launches. Keep the preparation window open until it finishes. Existing
saves, settings, and the installed mod are retained. Update Now restores the
previous program files if a replacement fails or an install is interrupted.

## Bundled mod and future updates

This Windows archive includes signed **Lumiose Online 1.8.2**
(internal **1.5.9 build 16**) for clean setup when the live manifest is unavailable.
The bundled mod SHA-256 is:
`2686fde88879b240b10abfab48d66b862d1b61eabbed55e65c8c81a273f212e7`.

Server-delivered raw mod builds are inspected locally to derive their supported
ABI, camera query locations and switch-table targets. Build IDs identify cached
versions and do not require registration. Server-supplied compatibility metadata
is optional. The signed startup updater can deliver Python launcher files, the
mod and map packs. The launcher verifies preparation before activating a version
and keeps startup output from the current attempt, including the runtime log.

## Native PC controls

WASD movement; mouse camera; E interact; Shift sprint; Space dodge; Ctrl crouch.
Tab toggles a valid lock-on and releases when its target is lost. Hold RMB to
aim a Poke Ball, LMB to throw, and release RMB to put the ball away. Wheel cycles
balls while aiming, or party members otherwise. Middle-click sends/switches or
recalls the selected Pokemon. Moves use 1/2/3/4; Q is Mega Evolution; R is Plus.

Esc opens the main menu or goes back. I opens Satchel, B Boxes, P Pokedex,
O Mable's Research, and M the map. Map: wheel zoom, WASD pan, E interact.
Satchel tabs: A/D. Menu up/down: W/S. Hover and click to select in menus.
Drag Pokemon between Box/party slots, and eligible items onto party members.
Shop and clothing clicks remain tied to the displayed item after scrolling or
changing tabs. Click outside a context menu to close it.

Prompts follow keyboard/mouse, Xbox or generic-controller input and configured
bindings. Mouse menus remain available with a controller connected. See
**docs/PC-CONTROLS.md** for the complete guide.

## Support

Please report bugs in the **LumioseOnline Discord**, including the affected
screen, the action and the log file. This release contains the accepted controls
changes; the separate graphics work is not included. Game ROMs, extracted game
assets, generated game libraries, saves, settings and caches are not distributed.

With a controller connected the cursor stays visible: click mod icons and menus directly. Keyboard-only players can hold Left Alt for overworld UI.
