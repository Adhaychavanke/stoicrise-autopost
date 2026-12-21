# StoicRise auto-poster

Posts 8 times a day (India time): photo at 2:37, 7:37, 12:37, 20:37 and a reel at 5:37, 9:37, 17:37, 23:37.
Each run posts live, at the time, like a normal post. Reels are the same card in 9:16 with a random track from music/.

Files you may edit:
- caption.txt  - caption (first line is swapped for the hook, e.g. "Man to Man :")
- style.txt    - what kind of posts the AI writes
- quotes.txt   - posts waiting to go out; a line with only --- separates posts
- music/       - put .mp3 tracks here; one is picked at random for each reel
- render.py    - NAME, HANDLE, sizes, reel length (REEL_SECONDS)

Secrets needed (Settings > Secrets and variables > Actions):
FB_PAGE_ID, FB_PAGE_TOKEN, GEMINI_API_KEY (and optionally GROQ_API_KEY)
