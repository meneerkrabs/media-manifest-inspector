# media-manifest-inspector

Read offered video, audio and subtitle metadata from local DASH and HLS manifests.

```sh
python3 -m pip install --require-hashes --only-binary=:all: -r requirements.txt
python3 -m unittest
python3 inspect_manifest.py example.m3u8
```

Use Python 3.11+. Pass a file or pipe UTF-8 into stdin. The example reports 720p at 1500 kbps. No media is downloaded. Offered quality is not measured playback quality. The CLI limits input to 2 MB.

## License

MIT. See LICENSE.
