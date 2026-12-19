"""An MCP client seat for a local two-player battle. No process or session controls."""
import argparse
from pathlib import Path
import sys
import threading

from mcp.server.mcpserver import MCPServer

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'src'))
from auto_heros3 import battle_duel as duel  # noqa: E402


def server(game: Path, seat: str) -> MCPServer:
    mcp = MCPServer('duel')
    lock = threading.Lock()

    @mcp.tool()
    def turn() -> dict:
        """等待自己的行动。waiting 时再次调用。红方 side=0，蓝方 side=1，active 为己方当前兵堆。
        只能按本次 turn 编号下令。terminal 表示结束，伤亡是本方视角。
        """
        return duel.observation(game, seat)

    @mcp.tool()
    def play(turn: int, action: str, target: int | None = None, spell: int | None = None,
             x: int | None = None, y: int | None = None) -> dict:
        """只为当前兵堆提交一次行动。attack 和 approach 指定敌军 target 编号，move 指定 x,y。
        wait 等待，defend 防御。cast 指定 spell 编号，按 target_kind 给 unit 兵堆 target、
        hex 坐标 x,y 或 none 无目标。施法后重新读取当前行动。返回 waiting 时调用 turn()。
        """
        with lock:
            return duel.submit(game, seat, dict(turn=turn, action=action, target=target,
                                                spell=spell, x=x, y=y))

    return mcp


if __name__ == '__main__':
    parser = argparse.ArgumentParser()
    parser.add_argument('--game-dir', required=True, type=Path)
    parser.add_argument('--seat', choices=duel.SEATS, required=True)
    args = parser.parse_args()
    server(args.game_dir.resolve(), args.seat).run()
