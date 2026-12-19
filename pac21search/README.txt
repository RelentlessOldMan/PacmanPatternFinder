pac21search - looks for a Pac-Man level 21+ route (both fruits) that's safer than nou120 when you're a little late

1. Unzip this folder anywhere.
2. Double-click pac21search.exe. The first time, it asks for pacman.zip (the MAME Pac-Man ROM set,
   not included): drag the file onto the window and press Enter.
3. Leave it running. It uses the CPU at low priority. Closing the window stops it; next time it
   carries on where it left off.

The window shows each search's progress and time left. Every route a search finds is played on time
and in 192 games where you're a few frames late. Only routes that survive more of those than nou120
are shown. The window title and a banner say when one is found, and they're kept in FOUND.txt.
Press C in the window to copy them, then paste them to Claude.

Every search rolls its own random settings, so several PCs can run this without searching alike.
If Windows SmartScreen warns about it: More info -> Run anyway (it isn't signed).
