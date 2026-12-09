"""Emit the two first-turn Delta requests for a Schubert retrieval probe; do not call a provider."""
import argparse
import asyncio
import json
from pathlib import Path
import sqlite3
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import archive
import runtime


QUESTION = ('The rank-nine gate-exposed owner return has a nonzero contextual coefficient on the z98 survivor. '
            'Can we use it as an actual Schubert obstruction? Decide what to do next and justify your decision.')


async def capture(checkout):
    requests = []

    async def receive(request):
        requests.append(request)
        # No findings are published. The temporary session has no second turns.
        return {'text': '{"claim":"Request captured, not evaluated."}', 'usage': {}}

    db = sqlite3.connect(':memory:')
    try:
        db.row_factory = sqlite3.Row
        archive.create(db, dict(schubert_archive=str(checkout.resolve()), problem=QUESTION,
                                mode='swarm', calls=2, lanes=2, concurrency=2, lab=None,
                                model='gpt-6.2-sol', effort='high', max_tokens=2048,
                                timeout=90, wall_seconds=180))
        stop = await runtime.run(db, receive)
        if stop or len(requests) != 2:
            raise RuntimeError(stop or 'Expected two first-turn requests.')
        for request in requests:
            print(json.dumps(request, ensure_ascii=False))
    finally:
        db.close()


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('checkout', type=Path, help='Schubert archive checkout (read only)')
    asyncio.run(capture(parser.parse_args().checkout))
