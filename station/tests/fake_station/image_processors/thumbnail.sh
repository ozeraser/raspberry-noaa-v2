#!/bin/bash
#
# Purpose: Test stand-in for scripts/image_processors/thumbnail.sh: copies the picture.
# Inputs:  1. width  2. input picture  3. output thumbnail
# Example: ./thumbnail.sh 300 in.jpg thumb/in.jpg
set -u
mkdir -p "$(dirname "$3")"
cp "$2" "$3"
