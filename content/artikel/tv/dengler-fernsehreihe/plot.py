import numpy as np
import matplotlib.pyplot as plt

t = np.linspace(0, 10, 400)
plt.figure(figsize=(7, 3.2))
plt.plot(t, np.exp(-0.3 * t) * np.cos(2 * np.pi * t))
plt.xlabel("t / s")
plt.ylabel("Amplitude")
plt.grid(True, alpha=0.3)

