#!/usr/bin/env bash
# Delete the whole lab. Rebuild with 01-cluster.sh and 02-apps.sh.
kind delete cluster --name sre-lab
