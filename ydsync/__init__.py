"""ydsync: клиент Яндекс Диска (зеркало облако -> устройство, по желанию и обратно) на документированном REST API."""
__version__ = "0.50.3"


def _mac_ca_bundle():
    """macOS-сборка (Python из PyInstaller) не видит системных сертификатов: без своего набора любой HTTPS-запрос
    падает с CERTIFICATE_VERIFY_FAILED. Подставляем набор certifi, если пользователь сам не задал SSL_CERT_FILE."""
    import os
    import sys
    if sys.platform != "darwin" or os.environ.get("SSL_CERT_FILE"):
        return
    try:
        import ssl
        vp = ssl.get_default_verify_paths()
        if vp.cafile and os.path.exists(vp.cafile) and not getattr(sys, "frozen", False):
            return
        import certifi
        if os.path.exists(certifi.where()):
            os.environ["SSL_CERT_FILE"] = certifi.where()
    except Exception:
        pass


_mac_ca_bundle()
