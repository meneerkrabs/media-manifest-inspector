"""Print offered quality and tracks from a local manifest or stdin."""
import json
import sys
from dataclasses import asdict
from manifest_quality_parse import parse_manifest, parse_tracks


def main():
    stream = sys.stdin.buffer if len(sys.argv) == 1 else open(sys.argv[1], 'rb')
    with stream:
        data = stream.read(2_000_001)
    if len(data) > 2_000_000:
        raise SystemExit('Manifest exceeds 2 MB')
    text = data.decode('utf-8-sig')
    print(json.dumps({'quality': asdict(parse_manifest(text)),
                      'tracks': [asdict(t) for t in parse_tracks(text)]}, indent=2))


if __name__ == '__main__':
    main()
