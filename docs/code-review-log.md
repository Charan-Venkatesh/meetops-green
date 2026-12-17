# Code review log (render-deploy vs main)

See [[index]]. Fixed: OAuth login-CSRF (state bound to a browser cookie, test added), unbounded upload buffering in `/agent/transcribe`, callback error handling, voice log trim.
Open, owner decision: demo tokens seeded on the public deploy (`SEED_DEMO`), loosened live eval assertions, agent books without confirmation, first names sent to the speech model, single secret for HMAC and Fernet.
