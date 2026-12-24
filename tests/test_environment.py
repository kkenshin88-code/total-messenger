"""개발 환경 기본 점검: 패키지 import와 보안 하한 버전."""

import sys
from importlib.metadata import version

from packaging.version import Version

import total_messenger

# 명세서 v2 '취약점 점검과 반영 사항'에서 정한 하한
SECURITY_MINIMUMS = {
    "starlette": "1.11.0",  # CVE-2026-155725 멀티파트 charset DoS
    "python-multipart": "0.0.35",  # CVE-2026-149228, CVE-2026-154331
}


def test_package_imports():
    assert total_messenger.__name__ == "total_messenger"


def test_python_version():
    assert sys.version_info >= (3, 13)


def test_security_minimum_versions():
    for package, minimum in SECURITY_MINIMUMS.items():
        installed = Version(version(package))
        assert installed >= Version(minimum), f"{package} {installed} < {minimum}"
