(Al6061 step-down roughing — 10 mm cutter — three Z levels)
(Expect rising VB/temp as depth increases; test hard-stop over time)
G21 G90 G17 G94
G0 Z15
M3 S3000
G0 X18 Y18
G0 Z5
G1 Z-0.8 F350
G1 X130 F700
G1 Y88
G1 X18
G1 Y18
G1 Z-1.6 F280
G1 X130 F620
G1 Y88
G1 X18
G1 Y18
G1 Z-2.5 F200
G1 X130 F480
G1 Y88
G1 X18
G1 Y18
G0 Z15
M5
M30
