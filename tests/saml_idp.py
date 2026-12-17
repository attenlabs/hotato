"""A SAML identity provider for tests: a key and certificate made here, and
responses signed with python3-saml's own signing helper (the tests write no
signature code). Used by test_cloud_saml*.py."""

from __future__ import annotations

import base64
import datetime as dt
import re
import uuid

from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from cryptography.x509.oid import NameOID
from onelogin.saml2.constants import OneLogin_Saml2_Constants as C
from onelogin.saml2.utils import OneLogin_Saml2_Utils as U

BASE = "https://hotato.example.test"
NS = ('xmlns:samlp="urn:oasis:names:tc:SAML:2.0:protocol" '
      'xmlns:saml="urn:oasis:names:tc:SAML:2.0:assertion"')


def make_cert(bits: int = 2048, days: int = 365, start_days: int = -1):
    key = rsa.generate_private_key(public_exponent=65537, key_size=bits)
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "test idp")])
    now = dt.datetime.now(dt.timezone.utc).replace(tzinfo=None)
    cert = (x509.CertificateBuilder().subject_name(name).issuer_name(name)
            .public_key(key.public_key()).serial_number(x509.random_serial_number())
            .not_valid_before(now + dt.timedelta(days=start_days))
            .not_valid_after(now + dt.timedelta(days=days)).sign(key, hashes.SHA256()))
    return (key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                              serialization.NoEncryption()).decode(),
            cert.public_bytes(serialization.Encoding.PEM).decode())


def _t(v):
    """A time as given (text, used as is) or as seconds from now."""
    return v if isinstance(v, str) else stamp(v)


def stamp(offset_s: int = 0) -> str:
    return (dt.datetime.now(dt.timezone.utc) + dt.timedelta(seconds=offset_s)).strftime("%Y-%m-%dT%H:%M:%SZ")


def sp_entity(org_id: str) -> str:
    return f"{BASE}/sso/saml/{org_id}/metadata"


def sp_acs(org_id: str) -> str:
    return f"{BASE}/sso/saml/{org_id}/acs"


class Idp:
    def __init__(self, entity="https://idp.example.test/meta", sso="https://idp.example.test/sso",
                 key_pem=None, cert_pem=None):
        self.entity, self.sso = entity, sso
        if key_pem is None:
            key_pem, cert_pem = make_cert()
        self.key, self.cert = key_pem, cert_pem

    # the provider's metadata, as an owner would paste it
    def metadata(self, *certs: str) -> str:
        certs = certs or (self.cert,)
        keys = "".join(
            '<md:KeyDescriptor use="signing"><ds:KeyInfo xmlns:ds="http://www.w3.org/2000/09/xmldsig#">'
            "<ds:X509Data><ds:X509Certificate>%s</ds:X509Certificate></ds:X509Data></ds:KeyInfo>"
            "</md:KeyDescriptor>" % re.sub(r"-----[A-Z ]+-----|\s", "", c) for c in certs)
        return ('<md:EntityDescriptor xmlns:md="urn:oasis:names:tc:SAML:2.0:metadata" '
                'entityID="%s"><md:IDPSSODescriptor '
                'protocolSupportEnumeration="urn:oasis:names:tc:SAML:2.0:protocol">%s'
                '<md:SingleSignOnService Binding="%s" Location="%s"/></md:IDPSSODescriptor>'
                "</md:EntityDescriptor>" % (self.entity, keys, C.BINDING_HTTP_REDIRECT, self.sso))

    def assertion(self, org_id, *, irt, email="bob@example.com", nameid=None, audience=None,
                  recipient=None, not_before=-10, not_after=300, aid=None, attrs=None,
                  sign=True, key=None, cert=None, sig_alg=C.RSA_SHA256, digest=C.SHA256,
                  issuer=None, confirm_after=None) -> str:
        acs = sp_acs(org_id)
        aid = aid or "_a" + uuid.uuid4().hex
        nameid = nameid if nameid is not None else email
        if attrs is None:
            attrs = {"email": [email]} if email else {}
        attr_xml = "".join(
            '<saml:Attribute Name="%s">%s</saml:Attribute>' % (
                n, "".join("<saml:AttributeValue>%s</saml:AttributeValue>" % v for v in vs))
            for n, vs in attrs.items())
        end = not_after if confirm_after is None else confirm_after
        confirm = '%sRecipient="%s"%s' % (
            "" if end is False else 'NotOnOrAfter="%s" ' % _t(end), recipient or acs,
            ' InResponseTo="%s"' % irt if irt else "")
        xml = (
            '<saml:Assertion xmlns:saml="urn:oasis:names:tc:SAML:2.0:assertion" ID="%s" '
            'Version="2.0" IssueInstant="%s"><saml:Issuer>%s</saml:Issuer><saml:Subject>'
            '<saml:NameID Format="urn:oasis:names:tc:SAML:1.1:nameid-format:unspecified">%s'
            '</saml:NameID><saml:SubjectConfirmation Method="urn:oasis:names:tc:SAML:2.0:cm:bearer">'
            "<saml:SubjectConfirmationData %s/></saml:SubjectConfirmation></saml:Subject>"
            '<saml:Conditions NotBefore="%s" NotOnOrAfter="%s"><saml:AudienceRestriction>'
            "<saml:Audience>%s</saml:Audience></saml:AudienceRestriction></saml:Conditions>"
            '<saml:AuthnStatement AuthnInstant="%s" SessionIndex="_s1"><saml:AuthnContext>'
            "<saml:AuthnContextClassRef>urn:oasis:names:tc:SAML:2.0:ac:classes:Password"
            "</saml:AuthnContextClassRef></saml:AuthnContext></saml:AuthnStatement>"
            "<saml:AttributeStatement>%s</saml:AttributeStatement></saml:Assertion>") % (
            aid, stamp(), issuer or self.entity, nameid, confirm, stamp(not_before),
            _t(not_after), audience or sp_entity(org_id), stamp(), attr_xml)
        if sign:
            xml = U.add_sign(xml, key or self.key, cert or self.cert, False, sig_alg,
                             digest).decode()
        return xml

    def response(self, org_id, *, irt, destination=None, sign="assertion", rid=None,
                 status="Success", issuer=None, assertion=None, sig_alg=C.RSA_SHA256,
                 digest=C.SHA256, key=None, cert=None, **kw) -> str:
        sign_assertion = sign in ("assertion", "both")
        if assertion is None:
            assertion = self.assertion(org_id, irt=irt, sign=sign_assertion, key=key, cert=cert,
                                       sig_alg=sig_alg, digest=digest, **kw)
        xml = (
            '<samlp:Response %s ID="%s" Version="2.0" IssueInstant="%s" Destination="%s"%s>'
            "<saml:Issuer>%s</saml:Issuer><samlp:Status><samlp:StatusCode "
            'Value="urn:oasis:names:tc:SAML:2.0:status:%s"/></samlp:Status>%s</samlp:Response>') % (
            NS, rid or "_r" + uuid.uuid4().hex, stamp(), destination or sp_acs(org_id),
            ' InResponseTo="%s"' % irt if irt else "", issuer or self.entity, status, assertion)
        if sign in ("response", "both"):
            xml = U.add_sign(xml, key or self.key, cert or self.cert, False, sig_alg,
                             digest).decode()
        return xml


def b64(xml) -> str:
    raw = xml if isinstance(xml, bytes) else xml.encode()
    return base64.b64encode(raw).decode()


def request_id_of(location: str) -> str:
    """The AuthnRequest id in an HTTP-Redirect sign-on URL."""
    from urllib.parse import parse_qs, urlsplit
    q = parse_qs(urlsplit(location).query)
    xml = U.decode_base64_and_inflate(q["SAMLRequest"][0]).decode()
    return re.search(r'ID="([^"]+)"', xml).group(1)
