"""Press the Run button on THIS file to open the portal in your browser.

A Streamlit app can't be started like a normal Python file,
so this file starts it for you (same as: streamlit run portal.py).
"""
import os
import subprocess
import sys

folder = os.path.dirname(os.path.abspath(__file__))

subprocess.run(
    [sys.executable, "-m", "streamlit", "run", os.path.join(folder, "portal.py")],
    cwd=folder,
)