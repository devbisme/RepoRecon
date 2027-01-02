#!/usr/bin/env python3
"""
Sort the repos in a RepoRecon topic file into a dozen categories by what they ARE.

1. A local LLM (Ollama) labels a random sample from name + description.
2. A softmax classifier is trained on those labels, using the topic's cached
   description embeddings (<topic>.vec.npz, see rank.py) plus word features.
3. The LLM also labels the repos the classifier is least sure of; retrain.
4. Every repo gets the LLM's label if it has one, else the classifier's.
Accuracy is estimated by 5-fold cross-validation on the random sample, i.e. as
agreement with the LLM, not with a human.

LLM labels are appended to <output>.labels.jsonl, so interrupted runs resume.

Usage:  ./kicad_categories.py kicad.json --year 2026
"""

import argparse
import csv
import json
import os
import random
import re
import sys
import time
from collections import Counter
from concurrent.futures import ThreadPoolExecutor

import numpy as np
import requests

CATEGORIES = [
    ("EDA & design software", "plugins, scripts, MCP servers, AI agents, converters, autorouters, viewers or any software tool for electronics/CAD work"),
    ("Libraries & templates", "collections of symbols, footprints, 3D models, design blocks, project templates, design rules"),
    ("Keyboards & input devices", "keyboards, macropads, hackpads, mice, game controllers, knobs/button boxes"),
    ("Audio & music", "synths, Eurorack, guitar pedals, amplifiers for audio, speakers, MIDI, music players"),
    ("Robotics, drones & vehicles", "robots, UAVs, flight computers, rockets, satellites, automotive, e-bikes, motor drivers/controllers"),
    ("Power & energy", "power supplies, DC-DC converters, battery chargers, BMS, solar, inverters, power distribution, power banks"),
    ("Sensing, IoT & automation", "sensor nodes, environmental/agri monitoring, smart home, industrial control, data loggers, trackers, security systems"),
    ("Radio & RF", "antennas, SDR, transceivers, LoRa/mesh radios, ham radio, RF amplifiers/filters, GNSS receivers"),
    ("Computers, dev boards & interfaces", "MCU/FPGA/SoC boards, breakouts, carriers, HATs, USB/serial adapters, programmers, hubs, retro computers, memory, networking"),
    ("Instruments, medical & science", "test equipment, meters, oscilloscopes, function generators, lab/physics gear, biomedical devices, analog front ends/ADC"),
    ("Lighting, displays & gadgets", "LED art, lamps, clocks, badges, games, toys, digital pets, wearables, business cards, keychains, cameras"),
    ("Learning & portfolios", "coursework, tutorials, practice exercises, portfolios, collections of misc projects, simple textbook circuits"),
    ("Unclear", "description does not say what the thing is"),
]
NAMES = [n for n, _ in CATEGORIES]
LETTERS = "ABCDEFGHIJKLM"
SYSTEM = (
    "You sort electronics repositories into categories by what the thing IS or does, ignoring which tools were used and how it was made.\n"
    + "\n".join(f"{l}. {n}: {d}" for l, (n, d) in zip(LETTERS, CATEGORIES))
    + """

Rules:
- Nearly every repo mentions KiCad, PCB, schematic or firmware. That says nothing about the category; look at the device's purpose.
- A is only for software whose users are doing design/CAD work. A physical device or board with firmware is never A.
- Prefer the specific purpose (audio, power, radio, robot...) over I. Use I for general-purpose boards and adapters.
- Use M only if neither name nor description reveals the function.
Answer with one letter."""
)


def repo_text(key, e):
    return f"{key.split('/')[1]}: {e.get('description') or ''}".replace("\n", " ")[:420]


def llm_label(model, text):
    """Category index, or None if the model is unreachable or answers nonsense."""
    body = {"model": model, "stream": False, "think": False, "keep_alive": "15m",
            "options": {"temperature": 0, "num_ctx": 2048, "num_predict": 4},
            "messages": [{"role": "system", "content": SYSTEM},
                         {"role": "user", "content": text + "\n\nCategory letter:"}]}
    for attempt in range(3):
        try:
            r = requests.post("http://localhost:11434/api/chat", json=body, timeout=120)
            m = re.search(r"\b([A-M])\b", r.json()["message"]["content"])
            return LETTERS.index(m[1]) if m else None
        except (requests.RequestException, KeyError, ValueError):
            time.sleep(3)
    return None


def label_all(keys, texts, labels, model, path):
    todo = [k for k in keys if k not in labels]
    t0 = time.time()
    with open(path, "a") as f, ThreadPoolExecutor(4) as pool:
        for n, (k, c) in enumerate(zip(todo, pool.map(lambda k: llm_label(model, texts[k]), todo)), 1):
            if c is not None:
                labels[k] = c
                f.write(json.dumps({"key": k, "category": NAMES[c]}) + "\n")
                f.flush()
            if n % 250 == 0 or n == len(todo):
                print(f"  labelled {n}/{len(todo)}  {time.time() - t0:.0f}s", file=sys.stderr, flush=True)


def features(keys, texts, repos, vec_path, vocab_size=6000):
    """Centred description embedding + TF-IDF of words and word pairs, each L2-normalised."""
    data = np.load(vec_path, allow_pickle=False)
    row = {str(i): n for n, i in enumerate(data["ids"])}
    vecs = data["vecs"]
    emb = np.zeros((len(keys), vecs.shape[1]), np.float32)
    missing = 0
    for n, k in enumerate(keys):
        j = row.get(str(repos[k]["id"]))
        if j is None:
            missing += 1
        else:
            emb[n] = vecs[j]
    if missing:
        print(f"Warning: {missing} repos have no cached embedding; using words only", file=sys.stderr)
    norm = lambda m: m / np.maximum(np.linalg.norm(m, axis=1, keepdims=True), 1e-9)
    emb = norm(emb)
    emb = norm(emb - emb.mean(0))

    docs = []
    for k in keys:
        name, _, desc = texts[k].partition(": ")
        name = re.sub(r"(?<=[a-z])(?=[A-Z])", " ", name)
        w = re.findall(r"[^\W_]{2,}", f"{name} {desc}".lower())
        docs.append(Counter(w + [f"{a} {b}" for a, b in zip(w, w[1:])]))
    df = Counter(t for d in docs for t in d)
    vocab = {t: i for i, (t, _) in enumerate(df.most_common(vocab_size))}
    tfidf = np.zeros((len(keys), len(vocab)), np.float32)
    for n, d in enumerate(docs):
        for t, c in d.items():
            if t in vocab:
                tfidf[n, vocab[t]] = (1 + np.log(c)) * np.log(len(docs) / df[t])
    return np.hstack([emb, norm(tfidf)])


def train(X, y, l2=2e-4, steps=300, lr=0.05):
    """Softmax regression, full-batch Adam."""
    W = np.zeros((X.shape[1] + 1, len(NAMES)), np.float32)
    m, v = np.zeros_like(W), np.zeros_like(W)
    X1 = np.hstack([X, np.ones((len(X), 1), np.float32)])
    Y = np.eye(len(NAMES), dtype=np.float32)[y]
    for t in range(1, steps + 1):
        g = X1.T @ (softmax(X1 @ W) - Y) / len(X) + l2 * W
        m = 0.9 * m + 0.1 * g
        v = 0.999 * v + 0.001 * g * g
        W -= lr * (m / (1 - 0.9**t)) / (np.sqrt(v / (1 - 0.999**t)) + 1e-8)
    return W


def softmax(z):
    e = np.exp(z - z.max(1, keepdims=True))
    return e / e.sum(1, keepdims=True)


def predict(X, W):
    return softmax(X @ W[:-1] + W[-1])


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("json_file")
    ap.add_argument("--year", help="only repos created in this year")
    ap.add_argument("--model", default="gemma4:12b-it-qat")
    ap.add_argument("--sample", type=int, default=3000, help="random repos for the LLM to label")
    ap.add_argument("--uncertain", type=int, default=3000, help="least-certain repos for the LLM to label")
    ap.add_argument("-o", "--output", help="CSV (default: <topic>_categories[_<year>].csv)")
    args = ap.parse_args()
    topic = os.path.splitext(args.json_file)[0]
    out = args.output or topic + "_categories" + (f"_{args.year}" if args.year else "") + ".csv"
    label_path = os.path.splitext(out)[0] + ".labels.jsonl"

    with open(args.json_file) as f:
        repos = {f"{e['owner']}/{e['repo']}": e for e in json.load(f)
                 if not args.year or (e.get("created") or "").startswith(args.year)}
    keys = sorted(repos)
    texts = {k: repo_text(k, repos[k]) for k in keys}
    labels = {}
    if os.path.exists(label_path):
        with open(label_path) as f:
            labels = {r["key"]: NAMES.index(r["category"]) for r in map(json.loads, f) if r["key"] in repos}
    print(f"{len(keys)} repos, {len(labels)} already labelled", file=sys.stderr, flush=True)

    sample = random.Random(0).sample(keys, min(args.sample, len(keys)))
    label_all(sample, texts, labels, args.model, label_path)
    X = features(keys, texts, repos, topic + ".vec.npz")
    pos = {k: n for n, k in enumerate(keys)}

    def fit():
        ks = [k for k in keys if k in labels]
        return train(X[[pos[k] for k in ks]], np.array([labels[k] for k in ks]))

    P = predict(X, fit())
    if args.uncertain:
        already = len([k for k in labels if k not in set(sample)])
        order = [keys[i] for i in np.argsort(P.max(1)) if keys[i] not in labels]
        label_all(order[:max(0, args.uncertain - already)], texts, labels, args.model, label_path)
        P = predict(X, fit())

    # Cross-validate on the random sample; labels from the uncertain set only ever train.
    held = [k for k in sample if k in labels]
    extra = [k for k in labels if k not in set(sample)]
    truth, guess, conf = [], [], []
    for fold in range(5):
        te = held[fold::5]
        tr = [k for i, k in enumerate(held) if i % 5 != fold] + extra
        p = predict(X[[pos[k] for k in te]], train(X[[pos[k] for k in tr]], np.array([labels[k] for k in tr])))
        truth += [labels[k] for k in te]
        guess += list(p.argmax(1))
        conf += list(p.max(1))
    truth, guess, conf = map(np.array, (truth, guess, conf))

    final = {k: labels.get(k, int(P[pos[k]].argmax())) for k in keys}
    with open(out, "w", newline="") as f:
        w = csv.writer(f)
        w.writerow(["name", "category", "labelled_by", "confidence", "created", "stars", "description", "url"])
        for k in keys:
            e = repos[k]
            w.writerow([k, NAMES[final[k]], "llm" if k in labels else "classifier",
                        "" if k in labels else f"{P[pos[k]].max():.2f}", (e.get("created") or "")[:10],
                        e.get("stars", 0), (e.get("description") or "").replace("\n", " "), e["url"]])

    n, N = Counter(final.values()), len(keys)
    est = np.bincount([labels[k] for k in held], minlength=len(NAMES)) / len(held)
    print(f"\n{N} repos -> {out}  ({len(labels)} labelled by {args.model}, the rest by classifier)")
    print(f"classifier agrees with LLM on {np.mean(truth == guess):.1%} of held-out random repos")
    print(f"\n{'category':38}{'repos':>7}{'share':>8}{'LLM sample':>12}{'recall':>8}{'precision':>11}")
    for c, _ in n.most_common():
        r = np.mean(guess[truth == c] == c) if (truth == c).any() else float("nan")
        p = np.mean(truth[guess == c] == c) if (guess == c).any() else float("nan")
        print(f"{NAMES[c]:38}{n[c]:7}{n[c] / N:8.1%}{est[c]:12.1%}{r:8.0%}{p:11.0%}")


if __name__ == "__main__":
    main()
