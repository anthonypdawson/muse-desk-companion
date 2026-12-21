# Assets you supply

The face page needs two files that are not in this repo, because they
are your character, not the project's:

- `idle.mp4`: a short, seamlessly looping portrait video of your
  companion character, shown full screen as the face. The reference
  build uses a 720x960 H.264 mp4, about 8 seconds long; the page
  loops it and resumes it after the tablet wakes.
- `poster.webp`: the loop's first frame, exported as a still image.
  The page shows the poster while the video loads, so exporting frame
  one, rather than any later frame, puts the face on screen instantly
  and starts the video over an identical picture, with no visible
  jump.

Put both files in this directory, next to this README. The server
serves them at `/assets/idle.mp4` and `/assets/poster.webp`.

Until you add them, the page still works; it just has no face.

## Framing: the page crops, so compose for the crop

Decide first how your device will sit. If it stands in portrait,
the page shows nearly the whole portrait frame, so compose the
portrait the way you want it seen. If it lies in landscape, the page
crops the portrait video down to the band described below, so
compose for that crop instead.

The video fills the screen with `object-fit: cover` and
`object-position: 50% 30%`. On a landscape tablet that shows only
about half the height of a portrait frame, a band running from
roughly 14% to 67% of the way down. Everything above and below that
band is cropped away. Compose for it: keep the face in the upper
middle of the frame, eyes somewhere around a third of the way down,
and nothing important at the very top edge. Ears are the classic
casualty. If your character has tall ears, give them headroom in the
portrait and expect the tips to clip on wide screens.

## Making a face with Muse

You do not need a character to start with. Ask Muse to make one, in
two steps: a portrait first, then that portrait animated into the
loop. The prompts below produced Pip, the example character in the
screenshots. Replace the bracketed description with your own.

Step 1, the portrait:

> Create a front-facing portrait of [character description]. The
> face sits in the upper two thirds of the frame, warm even light, a
> calm uncluttered background, portrait orientation.

Step 2, the idle loop, using that portrait as the source image:

> Create a short, seamless idle loop video of this character, around
> 6 to 8 seconds, portrait orientation, same framing as the source
> image. The motion is subtle and lifelike: gentle breathing, a slow
> blink now and then, a tiny sway of the head. The character stays in
> place, calm and present. No talking, no big movements, no camera
> zoom or pan. The loop joins seamlessly back to its start.

Every constraint in the second prompt earns its place: camera drift
reads as the character sliding around the desk, talking poses fight
the spoken replies, and a loop that does not end where it began
visibly jumps every few seconds.

Then export the finished loop's first frame as `poster.webp`.

A filmed loop works just as well; the page does not care how the
video was made. If a loop has a visible seam where it wraps, a short
crossfade of the last few frames into the first few, done in any
video editor, hides it.
