"""Sign a bridge request using a private, conversation-specific Ed25519 key."""
import argparse
import json
from pathlib import Path
import subprocess


def sign_request(request, key):
    if 'conversation_proof' in request:
        raise ValueError('request is already signed')
    if not key.exists():
        subprocess.run(['ssh-keygen', '-q', '-t', 'ed25519', '-N', '', '-f', str(key)],
                       stdin=subprocess.DEVNULL, check=True)
    public = subprocess.check_output(['ssh-keygen', '-y', '-f', str(key)],
                                     stdin=subprocess.DEVNULL, text=True)
    payload = json.dumps(request, sort_keys=True, separators=(',', ':'), allow_nan=False).encode()
    signature = subprocess.check_output(['ssh-keygen', '-Y', 'sign', '-f', str(key),
                                         '-n', 'bridge-request-v1'], input=payload)
    proof = {'key': ' '.join(public.split()[:2]), 'signature': signature.decode('ascii')}
    return {**request, 'conversation_proof': proof}


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('request', type=Path)
    parser.add_argument('--key', type=Path, required=True)
    args = parser.parse_args()
    print(json.dumps(sign_request(json.loads(args.request.read_bytes()), args.key)))
