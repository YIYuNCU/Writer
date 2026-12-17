from sqlalchemy import select

from .db import Entry, Project, refresh_derived, uid, write
from .library import router, to_doc

TEXT = """凌晨四点十七分，雾港的灯塔亮了。
林深是在一阵很轻的敲击声中醒来的。风把窗框吹得微微发颤，有什么东西一下一下碰着玻璃。他伸手摸到床头的眼镜，隔着蒙了一层水汽的窗子，看见一道白光正缓慢地扫过海面。
他坐了起来。
那座灯塔已经熄灭了整整十年。
光束掠过防波堤，掠过码头上倒扣着的小船，最后落进他租住的这间阁楼。旧木地板上浮起一道狭长的亮斑，像有人从门缝底下，悄悄塞进来一封信。
林深等着它再次转回来。十五秒，三十秒，一分钟。窗外只剩下浓得化不开的雾，连对岸仓库顶上常年亮着的那盏红灯也看不见了。
敲击声又响了起来。
这一次他听清了。声音来自楼下。
他披上外套，赤脚踩着吱呀作响的楼梯走下去。经过二楼时，房东太太的收音机还开着，断断续续地报着今天的潮汐时间。
“有人吗？”他隔着门问。
门外静了片刻，接着传来纸张摩擦地面的窸窣声。
一道白边从门下慢慢探了进来。"""


@router.post("/sample")
async def sample():
    async with write() as db:
        existing = await db.scalar(select(Project))
        if existing:
            return existing
        p = Project(
            id=uid(),
            title="雾港来信",
            info={
                "genre": "悬疑小说",
                "words": 3000,
                "goal": 100000,
                "idea": "停用十年的灯塔突然亮起，林深收到了一封寄自过去的信。",
                "sample": True,
            },
        )
        db.add(p)
        await db.flush()

        def add(kind, title, content="", parent="", body="", meta=None):
            e = Entry(
                id=uid(),
                project_id=p.id,
                kind=kind,
                title=title,
                content=content,
                body=body,
                rich=to_doc(body),
                parent=parent,
                position=len(db.new),
                meta=meta or {},
            )
            refresh_derived(e)
            db.add(e)
            return e.id

        root = add(
            "story",
            "故事总纲",
            p.info["idea"] + "\n他循着信封上的潮印，重新调查父亲最后一次出海的真相。",
        )
        a = add(
            "character",
            "林深",
            "旧照片修复师，二十九岁。因父亲的失踪离开雾港，十年后返乡。",
        )
        b = add("character", "沈遥", "雾港邮递员，熟悉每一条旧街道。")
        add(
            "relation",
            "儿时旧友",
            "多年未见，彼此有所隐瞒。",
            meta={"from": a, "to": b},
        )
        add("place", "白岬灯塔", "位于雾港北侧的孤岛，十年前停用。")
        add("clue", "灯塔的白光", "十年未亮的灯塔为什么在凌晨发光？")
        v = add("volume", "第一卷  潮汐", "林深回到雾港，调查灯塔与一封来信。", root)
        for i, title in enumerate(
            [
                "第一章  雾中灯塔",
                "第二章  无名来信",
                "第三章  旧船坞",
                "第四章  潮汐表",
                "第五章  守塔人",
            ]
        ):
            add(
                "chapter",
                title,
                [
                    "林深在凌晨看见停用的灯塔亮起，楼下传来敲门声。",
                    "信件没有署名，邮戳却来自十年前。",
                    "林深与沈遥重逢。",
                    "潮汐表中暗藏日期。",
                    "寻找最后一位守塔人。",
                ][i],
                v,
                TEXT if not i else "",
                {"links": [a]},
            )
        v = add("volume", "第二卷  暗流", "追查旧航线。", root)
        add("chapter", "第六章  无人岛", "两人踏上孤岛。", v)
        add("chapter", "第七章  回声", "旧电台中传出熟悉的声音。", v)
        return p
