#!/usr/bin/env python3
"""Record a real release as a GIF of four terminals. Needs Docker, ffmpeg and Pillow.

    demo/record.py record graceful    # runs a release and writes graceful.json
    demo/record.py record hasty       # the same with an app that exits at once on SIGTERM
    demo/record.py draw               # turns both into GIFs, and into one video

Everything shown happened, at the moment shown: output of the programs, states of the container, and the access log
of Traefik. Only the wording of the last two panes, the drawing and the speed are ours.
"""
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
import time

from PIL import Image, ImageDraw, ImageFont

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "tests"))
import rehearse  # noqa: E402

HERE = Path(__file__).resolve().parent
SPEED, FPS = 3, 6
WIDTH, HEIGHT, GAP, BAR, LINE = 1280, 620, 12, 42, 21
FONT = next(path for path in ("/System/Library/Fonts/Menlo.ttc",
                              "/usr/share/fonts/truetype/dejavu/DejaVuSansMono.ttf") if Path(path).exists())
BACK, PANE, TITLE, TEXT, DIM = "#101010", "#1b1b1b", "#2a2a2a", "#e6e6e6", "#8f8f8f"
GREEN, RED, AMBER = "#6cc26c", "#ff6b60", "#f0b040"
SLOW, JOB = 45, 30


class Pane:
    def __init__(self, title):
        self.title, self.lines = title, []

    def add(self, text, color=TEXT, at=None):
        self.lines.append((at or time.time(), text, color))


def perform(project, version):
    deploy = Pane("deploy")
    short = Pane("short requests, 4 clients")
    long = Pane(f"one request that takes {SLOW} s")
    old = Pane("old container and its background job")
    project.web.update(stop_grace_period="60s", volumes=[f"{project.path}:/w"])
    project.write()
    project.deploy(version)
    cid, = project.ids()
    address = rehearse.sh("docker", "inspect", "--format",
                          f'{{{{(index .NetworkSettings.Networks "{rehearse.RUN}").IPAddress}}}}',
                          cid).stdout.strip() + ":8000"
    done = threading.Event()
    names = {version: "old", "2": "new"}

    def count(load):
        previous = 0
        while not done.wait(1):
            with load.lock:
                total, failed, latest = load.count, len(load.failures), load.latest
            short.add(f"+{total - previous:<3} total {total:<5} failed {failed:<3} answered by {latest}",
                      RED if failed else TEXT)
            previous = total

    def request():
        long.add(f"$ curl http://app.test/slow/{SLOW}")
        result = rehearse.sh("curl", "-s", "-o", "-", "-w", " %{http_code} %{time_total}", "--max-time", "120", "-H",
                             f"Host: {project.host}", f"http://127.0.0.1:{rehearse.PORTS['web']}/slow/{SLOW}",
                             check=False).stdout.split()
        code, seconds = result[-2:]
        long.add(f"HTTP {code} after {float(seconds):.1f} s", GREEN if code == "200" else RED)
        if code == "200":
            long.add(f"answered by version {result[0]} ({names[result[0]]})", GREEN)

    def watch():
        health, journal = None, 0
        while not done.is_set():
            state = rehearse.sh("docker", "inspect", "--format", "{{.State.Status}} {{.State.Health.Status}}", cid,
                                check=False)
            now = state.stdout.strip() if state.returncode == 0 else "removed"
            if now != health:
                old.add(f"container: {now}", AMBER if "unhealthy" in now else TEXT)
                health = now
            path = project.path / "journal"
            lines = path.read_text().splitlines() if path.exists() else []
            lines = [line for line in lines if line.split()[0] == version]  # Not those of the new container.
            for line in lines[journal:]:
                old.add(f"job: {line.split()[1]}", GREEN if "finished" in line else TEXT)
            journal = len(lines)
            time.sleep(0.2)

    class Watched(rehearse.Load):
        latest = "old"

        def ask(self, *args, **options):
            status, body = super().ask(*args, **options)
            if status == 200 and body in names and not args:
                self.latest = names[body]
            return status, body

    with Watched(project.host) as load:
        begin = time.time()
        threads = [threading.Thread(target=target, args=args) for target, args in
                   ((count, (load,)), (request, ()), (watch, ()))]
        for thread in threads:
            thread.start()
        time.sleep(2)
        deploy.add("$ changeover deploy 2 --no-pull")
        process = project.start("2")

        def start_job():
            time.sleep(9)
            while f"{version} started" not in ((project.path / "journal").read_text()
                                               if (project.path / "journal").exists() else ""):
                # Both containers get requests by now. Ask until the old one has taken a job.
                asked = time.time()
                if load.ask(f"/job/{JOB}")[1] == version:
                    old.add(f"$ curl http://app.test/job/{JOB}", DIM, at=asked)
                time.sleep(1.5)
        starter = threading.Thread(target=start_job)
        starter.start()
        for line in process.stdout:
            line = line.rstrip()
            if line and not line.startswith(" "):  # Leaves out the progress lines of Compose.
                deploy.add(line)
        code = process.wait()
        deploy.add(f"exit code {code}", RED if code else GREEN)
        starter.join()
        threads[1].join()
        time.sleep(2)
        done.set()
        for thread in threads:
            thread.join()
    rehearse.time.sleep(1)
    old.add("Traefik: last request sent here", AMBER, at=rehearse.last_routed(address))
    old.add("Docker: SIGTERM", AMBER, at=rehearse.SIGNALS[cid])
    if not any("job: finished" in text for _, text, _ in old.lines):
        gone = next(at for at, text, _ in old.lines if "removed" in text or "exited" in text)
        old.add("job: never finished", RED, at=gone + 0.1)
    old.lines.sort(key=lambda line: line[0])
    return begin, [deploy, short, long, old]


def outcome(panes):
    """The rows of the summary, read from the recorded lines."""
    deploy, short, long, old = (" / ".join(line[1] for line in pane["lines"]) for pane in panes)
    failed = short.rsplit("failed ", 1)[1].split()[0]
    code = long.split("HTTP ", 1)[1].split()[0]
    return [("Deployment", *(("succeeded", GREEN) if "exit code 0" in deploy else ("failed", RED))),
            ("Failed short requests", failed, GREEN if failed == "0" else RED),
            (f"{SLOW} s request", f"HTTP {code}", GREEN if code == "200" else RED),
            ("Background job", *(("finished", GREEN) if "job: finished" in old else ("killed", RED)))]


def font(size, bold=False):
    return ImageFont.truetype(FONT, size, index=1 if bold and FONT.endswith("ttc") else 0)


HEADINGS = {"graceful": ("App finishes its work on SIGTERM", GREEN), "hasty": ("App exits at once on SIGTERM", RED)}


def scene(kind, recording):
    """The frames of one release, and its summary at the end."""
    panes, end = recording["panes"], max(line[0] for pane in recording["panes"] for line in pane["lines"])
    heading, color = HEADINGS[kind]
    width, height = (WIDTH - 3 * GAP) // 2, (HEIGHT - BAR - 3 * GAP) // 2
    image = None
    for number in range(int(end / SPEED * FPS) + 2):
        now = min(number / FPS * SPEED, end)
        image = Image.new("RGB", (WIDTH, HEIGHT), BACK)
        pen = ImageDraw.Draw(image)
        pen.text((GAP, 13), heading, font=font(22, True), fill=color)
        pen.text((WIDTH - GAP, 18), f"{now:.0f} s, played {SPEED} times faster", font=font(15), fill=DIM, anchor="ra")
        for index, pane in enumerate(panes):
            x, y = GAP + (index % 2) * (width + GAP), BAR + GAP + (index // 2) * (height + GAP)
            pen.rectangle((x, y, x + width, y + height), fill=PANE)
            pen.rectangle((x, y, x + width, y + 26), fill=TITLE)
            pen.text((x + 10, y + 4), pane["title"], font=font(15, True), fill=TEXT)
            shown = [line for line in pane["lines"] if line[0] <= now + 1e-6]
            for row, (at, text, shade) in enumerate(shown[-((height - 40) // LINE):]):
                top = y + 34 + row * LINE
                pen.text((x + 10, top), f"{at:4.0f}s", font=font(15), fill=DIM)
                pen.text((x + 62, top), text[:62], font=font(15), fill=shade)
        yield image
    for _ in range(FPS):
        yield image
    yield from table([kind], {kind: recording}, seconds=5)


def table(kinds, recordings, seconds):
    image = Image.new("RGB", (WIDTH, HEIGHT), BACK)
    pen = ImageDraw.Draw(image)
    columns = [440, 840] if len(kinds) == 2 else [640]
    left = 60 if len(kinds) == 2 else 240
    if len(kinds) == 1:
        heading, color = HEADINGS[kinds[0]]
        pen.text((left, 110), heading, font=font(30, True), fill=color)
    for column, kind in zip(columns, kinds):
        if len(kinds) == 2:
            for row, words in enumerate(({"graceful": ("App finishes", "its work"), "hasty": ("App exits", "at once")})[kind]):
                pen.text((column, 80 + row * 34), words, font=font(26, True), fill=HEADINGS[kind][1])
        for row, (name, value, color) in enumerate(outcome(recordings[kind]["panes"])):
            top = 200 + row * 72
            if column == columns[0]:
                pen.line((left, top - 18, WIDTH - left, top - 18), fill=TITLE, width=2)
                pen.text((left, top), name, font=font(26), fill=TEXT)
            pen.text((column, top), value, font=font(26, True), fill=color)
    for _ in range(int(seconds * FPS)):
        yield image


def encode(images, target):
    with tempfile.TemporaryDirectory() as frames:
        for number, image in enumerate(images):
            image.save(f"{frames}/{number:05}.png")
        source = ["ffmpeg", "-loglevel", "error", "-y", "-framerate", str(FPS), "-i", f"{frames}/%05d.png"]
        if target.suffix == ".mp4":
            options = ["-c:v", "libx264", "-pix_fmt", "yuv420p", "-r", "30", "-crf", "18", "-movflags", "+faststart"]
        else:
            options = ["-vf", "split[a][b];[a]palettegen=max_colors=48[p];[b][p]paletteuse=dither=none"]
        subprocess.run([*source, *options, str(target)], check=True)


def record(kind):
    version = {"graceful": "1", "hasty": "hasty"}[kind]
    project = rehearse.Project(f"demo-{kind}")
    try:
        rehearse.set_up([version, "2"])
        with rehearse.watch_signals():
            begin, panes = perform(project, version)
    finally:
        project.close()
        rehearse.tear_down()
    panes = [{"title": pane.title, "lines": [[round(at - begin, 2), text, color] for at, text, color in pane.lines]}
             for pane in panes]
    (HERE / f"{kind}.json").write_text(json.dumps({"panes": panes}, indent=1) + "\n")


def main():
    if sys.argv[1] == "record":
        record(sys.argv[2])
        return
    recordings = {kind: json.loads((HERE / f"{kind}.json").read_text()) for kind in HEADINGS}
    for kind, recording in recordings.items():
        encode(scene(kind, recording), HERE / f"{kind}.gif")
    for suffix in ("gif", "mp4"):
        both = [image for kind in HEADINGS for image in scene(kind, recordings[kind])]
        encode([*both, *table(list(HEADINGS), recordings, seconds=8)], HERE / f"both.{suffix}")


if __name__ == "__main__":
    main()
