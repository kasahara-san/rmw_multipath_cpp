#!/usr/bin/env python3
"""Initial private-CA enrolment. Runtime peers use mTLS, never self-reported IDs."""
import argparse
import datetime
import json
import os
from pathlib import Path
import uuid
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import ExtendedKeyUsageOID, NameOID


def save(path, data, mode, uid=0, gid=0):
    # Exclusive creation protects existing credentials and refuses symlinks.
    fd = os.open(path, os.O_WRONLY|os.O_CREAT|os.O_EXCL|os.O_NOFOLLOW, mode)
    with os.fdopen(fd, 'wb') as stream:
        stream.write(data)
    os.chown(path, uid, gid)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--authority', type=Path, default=Path('/var/lib/multipath/pki'))
    parser.add_argument('--output', required=True, type=Path)
    parser.add_argument('--uid', required=True, type=int)
    parser.add_argument('--gid', required=True, type=int)
    parser.add_argument('--peer-id', type=uuid.UUID)
    args = parser.parse_args()
    if os.geteuid() != 0:
        raise PermissionError('initial trusted enrolment requires the administrator')
    authority = args.authority
    authority.mkdir(parents=True, exist_ok=True, mode=0o700)
    st = authority.stat()
    if st.st_uid != 0 or st.st_mode & 0o077:
        raise PermissionError('CA directory must be private to root')
    now = datetime.datetime.utcnow()
    encoding = serialization.Encoding.PEM
    key_format = serialization.PrivateFormat.PKCS8
    if not (authority/'ca.key').exists():
        key = ec.generate_private_key(ec.SECP256R1())
        subject = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, 'ROS multipath local enrolment CA')])
        certificate = (x509.CertificateBuilder().subject_name(subject).issuer_name(subject)
            .public_key(key.public_key()).serial_number(x509.random_serial_number())
            .not_valid_before(now-datetime.timedelta(minutes=5))
            .not_valid_after(now+datetime.timedelta(days=3650))
            .add_extension(x509.BasicConstraints(ca=True, path_length=0), critical=True)
            .add_extension(x509.KeyUsage(False, False, False, False, False, True, True, False, False), critical=True)
            .sign(key, hashes.SHA256()))
        save(authority/'ca.key', key.private_bytes(encoding, key_format, serialization.NoEncryption()), 0o600)
        save(authority/'ca.crt', certificate.public_bytes(encoding), 0o644)
    ca_key = serialization.load_pem_private_key((authority/'ca.key').read_bytes(), None)
    ca = x509.load_pem_x509_certificate((authority/'ca.crt').read_bytes())
    output = args.output
    output.mkdir(parents=True, exist_ok=True, mode=0o700)
    if any(output.iterdir()):
        identity = json.loads((output/'identity.json').read_text())
        if args.peer_id and identity['peer_id'] != str(args.peer_id):
            raise ValueError('existing persistent PeerID differs; credentials were preserved')
        print(json.dumps(dict(peer_id=identity['peer_id'], reused=True, directory=str(output))))
        return
    os.chown(output, args.uid, args.gid)
    key = ec.generate_private_key(ec.SECP256R1())
    identifier = str(args.peer_id or uuid.uuid4())
    subject = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, identifier)])
    certificate = (x509.CertificateBuilder().subject_name(subject).issuer_name(ca.subject)
        .public_key(key.public_key()).serial_number(x509.random_serial_number())
        .not_valid_before(now-datetime.timedelta(minutes=5))
        .not_valid_after(now+datetime.timedelta(days=825))
        .add_extension(x509.BasicConstraints(ca=False, path_length=None), critical=True)
        .add_extension(x509.SubjectAlternativeName([x509.DNSName('multipath.peer'),
            x509.UniformResourceIdentifier('urn:rmw-multipath:peer:'+identifier)]), critical=False)
        .add_extension(x509.ExtendedKeyUsage([ExtendedKeyUsageOID.SERVER_AUTH,
            ExtendedKeyUsageOID.CLIENT_AUTH]), critical=False)
        .sign(ca_key, hashes.SHA256()))
    save(output/'peer.key', key.private_bytes(encoding, key_format, serialization.NoEncryption()), 0o600, args.uid, args.gid)
    save(output/'peer.crt', certificate.public_bytes(encoding), 0o644, args.uid, args.gid)
    save(output/'ca.crt', ca.public_bytes(encoding), 0o644, args.uid, args.gid)
    save(output/'identity.json', (json.dumps(dict(peer_id=identifier,
        certificate_sha256=certificate.fingerprint(hashes.SHA256()).hex()), indent=2)+'\n').encode(),
        0o600, args.uid, args.gid)
    print(json.dumps(dict(peer_id=identifier, reused=False, directory=str(output))))


if __name__ == '__main__':
    main()
