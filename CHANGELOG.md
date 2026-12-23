# What's new

Plain-language notes for each released milestone on the way to AstroStack 1.0.
The plan is in [`docs/ROADMAP-1.0.md`](docs/ROADMAP-1.0.md).

## 0.517.0 — Safer updates, clearer messages

Nothing here changes how your pictures look.

- **Updates wait for your jobs.** If a stack or an import is still running, the
  *App updates* card says so and the button reads **Update anyway**. Before, an
  update simply stopped a long stack, and it never restarted.
- **A stuck job is noticed.** If the app's one job queue stops moving for hours, or
  stops altogether, the Dashboard says so and links to the Jobs page. A job that
  crashes in an unusual way no longer holds up every job after it.
- **Going back to an older version is safer.** Update backups now also keep your
  calibration list and the app's other settings files. Going back to a version too
  old to read the backup is refused before anything changes. After a restore you are
  told to re-scan and check History.
- **Moon & Sun videos can't point the app elsewhere.** A file that only pretends
  to be a video can no longer make the app open other files or the internet.
- **The colour-pattern check in the report for Claude no longer mistakes normal
  lens vignetting for a sensor pattern.** It runs again by itself.
- **Clearer screens:** a finished job says "Done in 42 min" instead of
  "stack:Saving 1/1". The menu shows its scrollbar on shorter windows.
  "Try something new tonight" lists the easiest targets first. The plate-solving
  notices say what to do in Settings, in plain words.
- Two more clean-up buttons (deleting a calibration master, clearing the prepared
  full-size download) are refused while the folders are set up unsafely, like
  the others.

## 0.516.0 — A new "finished" look for Auto, to try

**A new look for the Auto button, switched off until you choose it.** Today Auto
makes a bright picture that shows everything: a grey, grainy sky, star cores burnt
to white, and on a big nebula a blue-green sky with pink instead of red. The new
*finished* look aims at a picture you would hang on the wall:

- the sky sits darker and smoother;
- bright galaxy cores and stars are held back, so they keep their detail and colour;
- on a frame that is mostly nebula, the colours are stretched together and anchored
  on the real dark sky, so the sky stays neutral, the stars stay white and the
  nebula stays red.

Nothing changes until you turn it on: **Settings → How pictures are made → Auto's
look → Use the new finished look**. Pictures Auto already made keep their look until
you press Auto again.

**See both before you pick.** The next time you press **Create a report for
Claude**, the report includes side-by-side pictures of both looks (today's on the
left, the new one on the right) on up to five of your own targets: a galaxy, a
nebula, a big nebula mosaic, a star cluster and a thin one.

**A sharper editor preview.** A single Seestar frame now previews at its full
size instead of half, so you can see what sharpening does. Big mosaics preview
exactly as before.

## 0.515.0 — Two picture options to try (both off)

Two new switches for the stacking itself. **Both are off**, so your pictures are
exactly as before. They will be shown to you side by side on your own targets, and
one becomes normal only if you pick it. You find both on the **Stack** page under
**Advanced options** (and in **Settings** for your defaults).

**Sky model per sub → "Gentle: tilt only".** Before stacking, the app takes the sky
glow out of every sub. Today it does that with a fine grid, which on a big faint
nebula (North America, Veil, Rosette, M31) takes most of the nebula away with the
sky. The gentle choice only removes the light-pollution slope, so the faint outer
parts stay. In tests on made-up subs it kept 70–94 % of a big faint nebula where the
fine grid kept almost none, and each sub is about ten times quicker to clean. It does
leave in any darkening towards the corners. "Gentle: tilt and curve" takes that out
as well, but keeps less of a very big nebula.

**Find hot pixels from your subs.** You have no darks, so stuck-bright pixels
are only cleaned after the colours are made. By then each one has spread into a
small coloured blob that leaves a trail across the picture as the sky drifts. With
this on, the app looks at up to 150 of the target's subs. It finds the single pixels
that are too bright (or stuck dark) in most of them and fixes them first, from their
same-colour neighbours. Stars move between subs, so they are not touched. In tests
it removed about 90 % of the coloured specks. If your subs did not move on the
sky at all, it does nothing rather than risk touching stars. The list is kept with
the target, so it is only worked out again when the subs change.
## 0.513.0 — Add tonight's subs in minutes

- **New, and off unless you turn it on for a target:** *Add new subs to the last
  stack (much faster)*. It is on the Stack page under **Advanced options**. Turn it
  on and press **Save as defaults**, and that target's automatic stacks stop
  re-reading every sub: they keep the last stack and add only the new ones. A night
  added to a big target takes minutes instead of hours. The Jobs page then says
  "Added 512 new subs to the last stack".
- It keeps one file of about 100 MB next to that target's pictures.
- If anything else changed since the last stack (your settings, a sub you
  un-accepted, the reference sub, the framing), or there are more new subs than
  old ones, it rebuilds from every sub by itself, as before. Drizzle and mosaics
  always rebuild from every sub.
- The picture can differ very slightly from a full rebuild (at most about 0.4 %
  of the brightness range in our tests): older subs keep the outlier clean-up
  they had.
  To rebuild from scratch, press Stack when there are no new subs.

## 0.512.4 — Tidier updates and a shorter menu

**Updates keep only the newest 3 backups.** Each update still backs up your data
before it starts the new version. Once the new version is running, older update
backups beyond the newest 3 are removed. Only the update's own backups are
touched, never your pictures or subs.

**A shorter menu.** *Your sky, so far*, *My life list* and *Your universe* are now
under **Extras** in the menu. Nothing is gone: one click opens Extras, and it opens
by itself when you are on one of those pages.

## 0.512.3 — Shorter notes

**Notes** on the Target page and the Dashboard now sit under the target's name and
show as one-line headlines. Press **Show more** to read one. Problems and
warnings still show in full.

## 0.512.2 — Simpler pages, faster drizzle

- **Editor:** your picture comes first and stays on screen while you scroll the
  controls. The explanation cards (what the object is, framing, "How's my stack?",
  the progress reel) are folded into one **About this picture** section under the
  editor.
- **Stack page:** **Start stacking**, the time and memory estimate, and the progress
  bar are at the top. When a stack finishes, **Open in editor** takes you straight to
  it.
- **Target page:** **Edit** is the one main button once a target has a picture.
  *Re-run QC + Solve* and *History* are under **More**.
- **Drizzle** does about a third less work per sub on its single thread, for exactly
  the same picture. Big drizzled targets finish sooner.
- **Full-size downloads** you have already made stay ready after an update that
  doesn't change how pictures are drawn. Before, every update threw them away and the
  next download of a big mosaic took minutes again.

## 0.512.1 — Moon & Sun, and faster pages

- **Moon & Sun:**
  - a Moon that isn't full (gibbous, with dark maria) now lines up properly; it used to
    come out soft or doubled;
  - drizzled pictures no longer pick up a faint coloured mesh when the brightness
    flickers between frames (thin cloud, auto-exposure);
  - stacks that aren't drizzled are a touch sharper.
- **Faster pages:**
  - the app now compresses what it sends your browser, so a big target's page loads
    about ten times less data;
  - a target's Planning tab only loads when you open it, which took most of the
    8–18 seconds the Target page needed to open.

## 0.512.0 — Milestone 1 (in progress): foundations

- **"Create a report for Claude".** Settings → Updates & upkeep → *App updates* now
  has a button that runs a set of read-only checks on your library and your NAS and
  gives you one file to send to Claude. The file holds numbers only: no location,
  file names or addresses. These checks decide how the picture-quality work in the
  next milestones gets built.
- **Seestar.**
  - AstroStack can now find your scope from inside Docker: it checks the home network
    your browser reached it on.
  - Scope addresses must be on your home network.
  - The connection survives the scope going offline (0.511.7).
- **Safer.**
  - The ASTAP setting can only run ASTAP (0.511.6).
  - The app answers only on home-network names, so a web page can't drive it through
    your browser.
  - A failed update leaves the old version running (0.511.13).
  - The app boots even on a full disk (0.511.9).
  - A damaged settings file is kept rather than silently reset (0.511.12).
- **Updates arrive by milestone.** The Update button now installs finished, released
  milestones only, instead of whatever passed its tests three days earlier.
