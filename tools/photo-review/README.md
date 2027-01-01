# Photo review

A quick visual pass over the photos in your OneDrive **Pictures** folder, to fix photos
that show the wrong way round and to keep dull ones (whiteboards, notes, documents) off
the photo frame.

**How it works**

- **One page per year.** Every photo is shown as a thumbnail, in folder order.
- **Already corrected.** Each photo is shown the way it will look after fixing. Where the
  AI is confident a photo is the wrong way round, it's already turned (marked **AI turned**).
  Where it thinks a photo isn't a real photo, it's already dimmed (marked **Hidden**).
- **No action means "this is right".** Just scroll past.
- **Click** a photo to turn it a quarter-turn clockwise. Keep clicking until it's right.
- **Right-click** a photo to hide or unhide it. **⟲** puts a photo back as it is in OneDrive.
- **Choosing a selection for the frame** (e.g. 40 of 850 wedding photos): tick **Choose photos for
  the frame**, press **Hide all** on the folder's heading, then click the photos you want to show.
  **⤢** (or double-click) shows a photo large: **←/→** to step through, **Space** to choose it or take
  it off. Then press **Send choices to the frame** (this turns nothing). **Undo choices** puts a
  folder back as it was. Hidden photos stay in OneDrive untouched.
- **Your choices are saved as you go,** so you can stop and carry on another time.
- **Nothing changes in OneDrive until you press Apply.**

**What Apply does**

- **Turned photos:** only the two bytes holding each photo's *rotation tag* are changed (EXIF
  "Orientation", plus the matching XMP tag if there is one). The picture itself isn't
  recompressed, and the date taken, camera details and location are kept exactly. A photo whose
  details can't be edited that safely is skipped, not risked. The file is uploaded back over
  itself and keeps its file dates.
- **Safety copies:** OneDrive keeps earlier versions (right-click → Version history), but only
  for about 30 days. The first copy of every photo the tool changes is also kept on this
  computer in `data\backups`; after 30 days that is the only copy of the original.
- **Hidden photos:** the list is saved to OneDrive as `Photo Frame\hidden.txt`. Photo Frame
  reads it and leaves those photos out. Nothing is deleted.
- **Limits:** only JPEG photos can be turned this way. HEIC and RAW (e.g. Nikon .NEF) files
  are skipped and listed.

## Tidy up (the second tab)

The **Tidy up** tab at the top of the page holds the other tools, in the order you'd use them.
Each one checks first and shows what it would do; nothing changes until you press the button
under the results and confirm. A progress bar shows how far a job has got.

1. **Organise someone's photos by year.** For a library of event and phone folders (Helen's): named
   folders move whole into their year (*2007/Thailand August 2007*), date-named folders (*202205_a*)
   and loose photos go into *2022/Phone* and so on. Only once the upload has completely finished,
   and never upload into that library with rclone again afterwards: it would bring back the old
   folders and a second copy of every photo. Only the named folders you tick move; plan again
   at any time to retry failures or tick more.
2. **Find duplicates.** Folders and files saved more than once. Year folders are kept; temporary
   folders and dumping folders like Camera Roll are cleared first. Tick what to remove and move it
   to the OneDrive recycle bin.
3. **Empty a folder into your filed folders.** Moves photos that exist only in one folder (an old
   mirror, a temp folder) into your filed folders, so that folder can then be deleted.
4. **Sort phone photos into year folders.** E.g. Camera Roll → *Andy's Photos/2016/Phone*. Choose
   whose year folders to use (Andy's or Helen's).
5. **Check turned photos.** Confirms each turned photo really changed in OneDrive.
6. **Find events in phone photos.** Since about 2014 most photos went into *<year>/Phone*.
   This suggests the trips among them (photos taken away from home, using the location each photo
   has saved; days without photos don't split a trip, a day at home does) and busy days (20+
   photos, e.g. Christmas). Name the ones you want, join any that belong together, and tick
   **File** to move them into their own folder in the year they started, e.g. *2019/Cornwall -
   August 2019* (videos from the same days go too). Optionally suggests place names from
   OpenStreetMap (one look-up per trip, remembered in `data\places.json`). Then Update the photo
   list so step 7 picks up the new folders.
7. **Event names for the frame.** Suggests a caption for each folder from its name, for the frame
   to show above the date: *Skiing in Flaine - March 2014* becomes **Skiing in Flaine**. Library
   and year folders, names like Phone or Camera Roll, and dates are left out; up to three levels are
   kept (*Dunorlan Farm · Rennovation 2 · bed 3*). Change or clear any name and press Save (kept in
   `data\captions.json`; a folder that's moved or renamed gets a fresh suggestion), then **Send
   choices to the frame**. Nothing in OneDrive is renamed.

After moving or deleting, press **Update the photo list** so the gallery catches up.
The same tools can also be run from the command line (`duplicates.py`, `rehome.py`,
`sort_by_year.py`, `verify.py`; add `--help` for the options).

## Setting it up (Windows)

1. **Install Python 3.11 or later** from python.org, ticking **Add python.exe to PATH**.
2. **Copy this folder** (`photo-review`) anywhere on the PC.
3. **Double-click `run.bat`.**
   - The first time, it installs what it needs (a few minutes).
   - It asks whether to add the optional **"not interesting" detector**. Say **Y** to have
     whiteboards, notes, documents and screenshots spotted for you. It's an extra 1 GB or so.
   - It then opens the tool in your web browser.
4. **Sign in:** click **Sign in to OneDrive**, go to microsoft.com/link on your phone,
   and enter the code shown.
5. **Scan:** click **Scan OneDrive**.
   - It lists your Pictures folder, downloads a small preview of each photo, then lets
     the AI look at every one.
   - For about 13,000 photos, allow an hour or two the first time. Later scans only
     handle new photos.
6. **Review** a year at a time, then click **Apply**.

To use it again later, double-click `run.bat`. Close its black window to stop the tool.

## Good to know

- **Where the tool runs:** everything runs on this PC, at `http://localhost:8765`. No photos
  are sent anywhere except back to your own OneDrive.
- **The AI models:**
  - **Orientation:** ResNeXt-50 from *check_orientation* (V. Iglovikov, Apache 2.0),
    converted to ONNX.
  - **"Not interesting" (optional):** OpenAI's CLIP, via open_clip. It flagged too many real
    photos, so it is **off by default**. To switch it on, create `data\config.json`
    containing `{"spot_not_interesting": true}`.
  - Both are downloaded once into `data\models`.
- **Confidence thresholds:** suggestions are only applied when the AI is at least 80% sure
  (rotation) or 60% sure ("not interesting"). Hover over a photo to see what it thought.
- **Your data:** the `data` folder holds your sign-in, the previews, your choices and the
  backups of your original photos. **Don't delete it**, or the `data\backups` folder inside it:
  after 30 days those backups are the only copies of the originals. To start the review afresh,
  delete just `data\review.db`, and only after **Check turned photos** reports all good: it
  holds the record of what was turned, which the check and Repair rely on. The sign-in (`data\token.json`) gives access to your OneDrive,
  so don't copy the `data` folder to other people.
