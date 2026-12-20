# Assets you supply

The face page needs two files that are not in this repo, because they
are your character, not the project's:

- `idle.mp4`: a short, seamlessly looping portrait video of your
  companion character, shown full screen as the face. A few seconds is
  enough; the page loops it and resumes it after the tablet wakes.
  Portrait orientation suits a tablet propped on a desk. The page uses
  `object-fit: cover` with the crop biased toward the top of the frame,
  so keep the face in the upper two thirds.
- `poster.webp`: a still frame shown while the video loads. Export
  one frame of the loop.

Put both files in this directory, next to this README. The server
serves them at `/assets/idle.mp4` and `/assets/poster.webp`.

Until you add them, the page still works; it just has no face.
