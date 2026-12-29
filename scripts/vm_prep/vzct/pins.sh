# Everything the ubuntu_vzct snapshot pins, in one place (sourced by the scripts of this directory; values from the
# caller's environment take precedence). Change a pin here, rebuild the image, and rebuild the episode package
# (make_episode_package.py) on the image's Python build: the protected scan_00_coarse hashes pin the numerics.

# The vzct-bench source that goes into /opt/vzct-bench/src: a commit of the local checkout (git archive), or the
# checkout's HEAD when empty. The resolved commit is recorded in /opt/vzct-bench/COMMIT.
VZCT_COMMIT=${VZCT_COMMIT:-}

# python-build-standalone (astral-sh), CPython 3.13 "install_only" for glibc x86-64; the same build as the stm
# snapshot. Not the Ubuntu 22.04 python3 (3.10): vzct-bench needs >= 3.11.
PY_RELEASE=${PY_RELEASE:-20261110}
PY_VERSION=${PY_VERSION:-3.13.18}
PY_SHA256=${PY_SHA256:-50c774f6674740739f791c05a9177ed03e2fe02abebda9bca3512eb7309b37cc}
PY_URL=${PY_URL:-https://github.com/astral-sh/python-build-standalone/releases/download/${PY_RELEASE}/cpython-${PY_VERSION}%2B${PY_RELEASE}-x86_64-unknown-linux-gnu-install_only.tar.gz}

# Python packages (the versions of vzct-bench's uv.lock). The service venv needs only numpy and scipy; the agent-side
# console venv gets all of them. PySide6_Essentials 6.12 wheels are manylinux_2_34 (Ubuntu 22.04: glibc 2.35).
NUMPY_PIN=${NUMPY_PIN:-numpy==2.5.5}
SCIPY_PIN=${SCIPY_PIN:-scipy==1.18.1}
SITK_PIN=${SITK_PIN:-SimpleITK==2.6.0}
PYNRRD_PIN=${PYNRRD_PIN:-pynrrd==1.1.4}
PYSIDE_PIN=${PYSIDE_PIN:-PySide6_Essentials==6.12.1 shiboken6==6.12.1}
RTK_PIN=${RTK_PIN:-itk-rtk==3.0.0 itk==5.4.8}

# 3D Slicer, installed by OSWorld-Science scripts/vm_prep/radiology/slicer_setup.py at /opt/Slicer-<ver>-linux-amd64
# (symlink /opt/Slicer, so the binary is /opt/Slicer/Slicer). slicer_setup.py downloads the current release unless a
# tarball is given; vzct_setup.py --verify refuses an install that is not this version. SLICER_SHA256, when set, is
# checked against SLICER_TARBALL on the host before upload.
SLICER_VERSION=${SLICER_VERSION:-5.12.4}
SLICER_TARBALL=${SLICER_TARBALL:-}
SLICER_SHA256=${SLICER_SHA256:-}

# The account the agent works as in the OSWorld base image, and the instrument's service account.
AGENT_USER=${AGENT_USER:-user}
SVC_USER=${SVC_USER:-ctsim}
