![Becquerello](docs/logo.png)

Becquerello maps radioactive sources with a 3D printer and a pocket gamma-ray spectrometer. It is a teaching instrument for science communication, a [Chi Cubo](https://chicubo.it) project.

Website: https://becquerello.chicubo.it

![Reconstructed thorium in a pen](docs/preview.png)

## What it does

The printer moves a collimated spectrometer over an object. At every point the program saves a full energy spectrum, so maps for any energy window can be made after the scan. A web page shows the map while it grows, on a phone or a computer. The page is in Italian.

## Hardware

- Creality Ender 3 Pro, or another printer with Marlin firmware. The hot end is removed from the carriage and stays cold.
- RadiaCode 110, connected by USB
- A lead collimator and a holder printed in PETG: [STL](hardware/becquerello-v1-holder.stl)
- A printed A4 grid for the bed: [PDF](hardware/becquerello-v1-grid-a4.pdf)
- Optional: a USB or network webcam

Building guide: https://becquerello.chicubo.it/build.html

## Try it without hardware

```bash
python3 scanner.py --demo
```

Open the address it prints, including the `?k=` key.

## Install

```bash
python3 -m venv venv
venv/bin/pip install -r requirements.txt
venv/bin/python scanner.py --setup
```

`--setup` enables the Z axis. Use it only in front of the printer. Without it, the program moves only X and Y.

On Linux the RadiaCode needs a udev rule:

```
SUBSYSTEM=="usb", ATTR{idVendor}=="0483", ATTR{idProduct}=="f123", MODE="0666"
```

## Data

Each scan is a folder with `meta.json` (area, step, energy calibration) and `punti.csv` (one row per stop, with position, live time and the spectrum as `channel:counts`).

## Safety

- Never open or take apart a radioactive source.
- The program never heats the printer and never homes Z. Homing Z would lower the head onto the objects.
- Do not expose the control page to the Internet. Use a VPN.
- Handle lead with gloves and wash your hands.
- Becquerello does not detect alpha particles or contamination.

## Licence

Code: [MIT](LICENSE), copyright Nicolò Bagnasco, Chi Cubo. The Becquerello and Chi Cubo names and logos are not covered by the licence.
