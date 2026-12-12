#!/bin/sh
set -e

SCRIPT_DIR="$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)"
cd "$SCRIPT_DIR"

echo "Installing LG ThinQ 0.5.21 PG3 dependencies..."

# Install normal PG3/user dependencies.  awscrt is intentionally NOT listed
# here because compiling AWS CRT from source on FreeBSD/eisy can be very CPU
# intensive.  Current eisy firmware already provides a working awscrt runtime.
python3 -m pip install --user --no-cache-dir -r requirements.txt || exit 1

# PG3 may not expose the admin user-site to the plugin runtime.  Put only the
# pure-Python ThinQ SDK layers in this plugin's private lib directory.
# --no-deps is intentional so pip cannot attempt an awscrt source build.
rm -rf ./lib
mkdir -p ./lib
python3 -m pip install --no-cache-dir --no-deps --target ./lib     "thinqconnect==1.0.13" "awsiotsdk==1.29.0" || exit 1

echo "Verifying LG ThinQ runtime imports..."
python3 ./compat_check.py || exit 1

exit 0
