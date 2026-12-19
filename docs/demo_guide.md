# Demo walkthrough (about 5 minutes)

All demo data is **fictional**. The banner on the dashboard says so. Nothing is real telemetry or a real flight.

1. Start the backend and frontend (see README). Open http://127.0.0.1:5173.
2. **Server connection** shows green "Server connected", the ledger source (`offline_feed`) and whether ffprobe is installed. The default feed reads the checked-in simulated JSONL files without changing them.
3. **Route and stretches** -> *Load demo route (fictional)*. Route name, 6,250 m length, 26 points and file info appear.
   - Change the stretch length to 1000, start km to 50.25, width to 40 and press *Generate stretches*. The table shows 7 stretches with the last one 250 m, internal chainage from 0, and kilometre labels such as `50+250`.
   - Upload `sample_data/railway_route.kml` with *Choose File* then *Import route* to show KML works. Try a text file to see the error message.
4. **Dashboard**: overview figures, map coloured by fictional sample ledger state (click a stretch for its popup), drone panel, simulated evidence metadata and event feed. The offline fixtures provide the latest sample battery/position values, but their `time_utc` does not establish separate heartbeat or GPS receipt times; both freshness fields therefore show "Unavailable". Evidence rows are metadata only, not media files or Brain associations. All of these values are simulated.
5. **Photo and video import**: choose a JPG/PNG/MP4/MOV, optionally enter a drone ID, press Import. Open *Details* on a row to see raw camera time, time basis and SHA-256. A file without GPS shows "Unavailable" for coordinates.
6. **Reports**: download PDF, CSV, GeoJSON and KML. Open the CSV in Excel, the KML in Google Earth, the GeoJSON in QGIS.

Tip: with the demo route at 500 m, the sample ledger gives all seven states. If you re-generate with another length, sample states are applied by stretch number.
