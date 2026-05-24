# ================== IMPORT ==================
import asyncio
import datetime
import io
import os
import random
import sqlite3
import time
from threading import Thread

import discord
import matplotlib
matplotlib.use("Agg")  # 헤드리스 환경용 (GUI 없음)
import matplotlib.pyplot as plt
import matplotlib.dates as mdates
import matplotlib.font_manager as fm
from discord.ext import commands, tasks
from flask import Flask, jsonify

# ================== CONFIG ==================
TOKEN           = os.getenv("TO