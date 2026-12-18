"""Exercise the linked Thumb functions on simulated registers, without a board."""
from pathlib import Path
from struct import pack, unpack
from elftools.elf.elffile import ELFFile
from unicorn import Uc, UC_ARCH_ARM, UC_MODE_THUMB, UC_MODE_MCLASS, UC_HOOK_MEM_WRITE, UC_HOOK_MEM_READ
from unicorn.arm_const import UC_ARM_REG_LR, UC_ARM_REG_SP, UC_ARM_REG_PC, UC_ARM_REG_R0

build = Path(__file__).resolve().parents[1] / "build"
base = build / "CCL-Switch-A01-v0.1.0.elf"
arm = Uc(UC_ARCH_ARM, UC_MODE_THUMB | UC_MODE_MCLASS)
for addr, length in ((0x8000000,65536),(0x20000000,20480),(0x40000000,0x30000),(0xe000e000,0x2000)):
    arm.mem_map(addr, length)
with base.open("rb") as file:
    elf = ELFFile(file)
    sym = {s.name: s["st_value"] for s in elf.get_section_by_name(".symtab").iter_symbols()}
    for seg in elf.iter_segments():
        if seg["p_type"] == "PT_LOAD" and seg["p_filesz"]:
            arm.mem_write(seg["p_vaddr"], seg.data())

A, B = 0x40010800, 0x40010c00
TIM, RCC = 0x40000000, 0x40021000
output = {A:0,B:0}
writes = []


def write(addr, value):
    arm.mem_write(addr, pack("<I",value))


def read(addr):
    return unpack("<I", arm.mem_read(addr,4))[0]


def clock(uc, mode, addr, size, value, ctx):
    if addr == RCC and read(RCC) & (1<<24):
        write(addr, read(addr) | (1<<25))
    if addr == RCC+4:
        write(addr, read(addr) | ((read(addr)&3)<<2))


def track(uc, mode, addr, size, value, ctx):
    port = addr-0x10
    if port in output:
        if (value | value>>16) & 3:
            assert not (output[A]&0x118 or output[B]&32), "address changed while enabled"
        output[port] = (output[port] | (value&65535)) & ~(value>>16)
        writes.append((port,value))


arm.hook_add(UC_HOOK_MEM_READ, clock, begin=RCC, end=RCC+4)
arm.hook_add(UC_HOOK_MEM_WRITE, track, begin=A, end=B+0x14)
sp, done = 0x20004f00, 0x800f000


def run(name, *args):
    arm.reg_write(UC_ARM_REG_SP, sp)
    for i, v in enumerate(args):
        arm.reg_write(UC_ARM_REG_R0+i, v)
    arm.reg_write(UC_ARM_REG_LR, done|1)
    arm.emu_start(sym[name]|1, done, count=50000)
    assert arm.reg_read(UC_ARM_REG_PC) == done, name
    return arm.reg_read(UC_ARM_REG_R0)


def off():
    assert not (output[A]&0x118 or output[B]&32)


run("board_init")
off()
assert read(TIM+0x28)==4799 and read(TIM+0x2c)==9999
assert (read(A)&0xf00ff)==0x30033 and (read(A)>>12)&15==3
assert (read(A+4)&15)==3 and (read(B)&0xf000ff)==0x300033
assert read(0x4001000c)>>12 & 15 == 1  # EXTI7 routes to port B
state, reply = 0x20004000, 0x20004100


def advance(op=0, seq=0, a=0, b=0):
    write(sp, a | (b<<8))
    run("advance", reply, state, op, seq)
    return arm.mem_read(reply,1)[0]


assert advance(3)==0
seq=0
for a in range(5):
    for b in (0,5,6,7,8):
        if not (a or b):
            continue
        seq+=1
        assert advance(1,seq,a,b)==1
        off()
        for tick in (10,11,21,22,222,223):
            write(TIM+0x24,tick)
            assert advance()==(2 if tick==223 else 1)
            if tick<22:
                off()
            else:
                assert output[A]&0x118 == ((0x18 if a else 0)|(0x100 if b else 0))
                assert output[B]&32 == (32 if b else 0)
            if tick>=11:
                assert output[A]&3 == (max(0,a-1))
                assert output[B]&3 == (max(0,b-5))
        assert advance(2)==0
        off()
assert seq==24
for stage in (0,11,22,223):
    seq+=1
    assert advance(1,seq,4,8)==1
    for t in (11,22,223):
        if stage>=t:
            write(TIM+0x24,t)
            advance()
    assert advance(2)==0
    off()
    write(TIM+0x24,300)
    assert advance()==0
    off()

assert advance(1,seq+1,1,5)==1
for t in (11,22,223):
    write(TIM+0x24,t)
    advance()
assert output[A]&0x118 and output[B]&32
write(TIM+0x10,1)
run("TIM2_IRQHandler")
off()
assert run("board_enable",1,5)==0
off()
assert advance()==3 and advance(3)==3
assert advance(4)==0
assert advance(1,1,3,7)==1
write(TIM+0x24,11)
advance()
write(TIM+0x24,22)
write(TIM+0x10,1)
assert advance()==3
off()
print("ARM image: GPIO setup, 24 routes, timing, four OFF phases, timeout ISR and pending fault OK")
