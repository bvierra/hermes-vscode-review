"""Tests for mapping Windows UNC workspace paths onto WSL paths."""

from __future__ import annotations

from hermes_review_broker.paths import unc_to_wsl


def test_unc_variants():
    assert unc_to_wsl(r"\\wsl.localhost\Arch\home\user\x") == "/home/user/x"
    assert unc_to_wsl("//wsl$/arch/home/user/x") == "/home/user/x"
    assert unc_to_wsl(r"\\WSL.LOCALHOST\Arch\home\user\x") == "/home/user/x"
    assert unc_to_wsl(r"C:\x") is None


def test_unc_mixed_slashes_and_trailing_separator():
    assert unc_to_wsl(r"\\wsl.localhost\Arch/home\user/x/") == "/home/user/x"
    assert unc_to_wsl(r"\\wsl$\Ubuntu-22.04\srv\app") == "/srv/app"


def test_unc_distro_root_is_slash():
    assert unc_to_wsl(r"\\wsl.localhost\Arch") == "/"
    assert unc_to_wsl("//wsl$/Arch/") == "/"


def test_non_wsl_inputs_are_none():
    assert unc_to_wsl("") is None
    assert unc_to_wsl("/home/user/x") is None
    assert unc_to_wsl(r"\\server\share\x") is None
    assert unc_to_wsl(r"\\wsl.localhost") is None
    assert unc_to_wsl("//wsl.localhost//home/x") is None
