# POE2 Buff Overlay

![POE2 Buff Overlay](screenshot.jpg)

Copies the Path of Exile 2 buff icons into a small window you can place anywhere.

**Use this at your own discretion and risk. The Path of Exile terms of service are not in favor of an application like this.**

Download `POE2 Buff Overlay.exe` from [Releases](https://github.com/MuriloRM/POE2-Buff-Overlay/releases). Keep the exe in its own folder. Settings and saved buffs are stored next to it.

## First launch

Click the top-left of the buff bar, then the bottom-right below the numbers. That area is remembered. You can pick it again from the Window tab.

The program reads those buffs off the screen, so that part of the screen has to stay visible. Another overlay on top of them will block detection.

## Adding buffs

On the Buffs tab, choose **Capture icon**, click the two corners of the icon square (leave the numbers out), then name it.

**Extra pixels** is how much live image is copied under that icon. Use `0` for a buff that never changes. Use enough pixels to cover a charge, a timer, or both. **Apply** saves a new height. **Delete** removes that buff.

You can also drop PNG files into the folders beside the exe:

- `buffs/static` shows the saved picture.
- `buffs/dynamic` adds one line under the icon.
- `buffs/dynamic2` adds two lines.

Crop each file to the icon square only, at the same UI scale as the game.

## Using it

Drag the overlay to move it. Double-click it, or choose **Show** on the tray icon, to open the options again. Starting the program while it is already open brings that window back.

- **Display**: opacity, size from 20% to 400%, distance between buffs, and a template box for placing the overlay when nothing is showing.
- **Timing**: refresh speed, and slower checks after a while with no buffs.
- **Window**: lock position, clickthrough, close to tray, and minimize to tray.
- **Update**: downloads a newer release when one is published.
