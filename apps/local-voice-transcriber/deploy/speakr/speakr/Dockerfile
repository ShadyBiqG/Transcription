FROM learnedmachine/speakr:0.11.3@sha256:e97f9362a5b2b96ddc0e2a7d646fbf535994b80b70021c97438d84b46d68d35e
COPY patch_voice_check.py /tmp/patch_voice_check.py
RUN python /tmp/patch_voice_check.py && rm /tmp/patch_voice_check.py
