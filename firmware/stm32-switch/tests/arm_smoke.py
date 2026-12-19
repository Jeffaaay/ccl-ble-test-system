"""Exercise the linked Thumb functions on simulated registers, without a board."""
from pathlib import Path
import argparse
from struct import pack, unpack
from elftools.elf.elffile import ELFFile
from unicorn import Uc, UC_ARCH_ARM, UC_MODE_THUMB, UC_MODE_MCLASS, UC_HOOK_MEM_WRITE, UC_HOOK_MEM_READ
from unicorn.arm_const import UC_ARM_REG_LR, UC_ARM_REG_SP, UC_ARM_REG_PC, UC_ARM_REG_R0

parser = argparse.ArgumentParser()
parser.add_argument("--board", choices=("2EN", "8TO1"), default="2EN")
single = parser.parse_args().board == "8TO1"
base = Path(__file__).resolve().parents[1] / (
    "build-8to1/CCL-Switch-8TO1-v0.1.0.elf" if single else "build/CCL-Switch-2EN-PA3-PA8-v0.1.1.elf")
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
enable_mask = (1 << 3) if single else (1 << 3) | (1 << 8)
address_mask = 7 if single else 3
retired = {A:4, B:5}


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
    port = A if addr < B else B
    offset = addr - port
    pin = retired[port]
    if offset <= pin//2 < offset+size:  # CRL, including subword writes
        config = (value >> (4*pin - 8*offset)) & 15
        old = (read(port) >> (4*pin)) & 15
        assert config == 4 or config == old == 0, "retired pin must stay floating"
    assert offset != 0x0c, "ODR write touches a retired pin"
    if 0x10 <= offset < 0x14:  # BSRR, including high-half reset writes
        value <<= (offset-0x10)*8
    elif 0x14 <= offset < 0x18:  # BRR
        value <<= 16 + (offset-0x14)*8
    else:
        return
    touched = (value | value>>16) & 0xffff
    assert not touched & (1 << pin), "set/reset of retired PA4 or PB5"
    if port == A and touched & enable_mask:
        assert offset == 0x10 and size == 4, "expected a single GPIOA BSRR word"
    if single:
        assert not touched & (0x100 if port == A else 3), "unexpected drive on spare PA8 or PB0/1"
    if touched & address_mask:
        off()
    output[port] = (output[port] | (value&65535)) & ~(value>>16)
    writes.append((port,value))


arm.hook_add(UC_HOOK_MEM_READ, clock, begin=RCC, end=RCC+4)
arm.hook_add(UC_HOOK_MEM_WRITE, track, begin=A, end=B+0x17)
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
    assert not output[A] & enable_mask, "expected both banks off"


def selected(a, b):
    assert output[A] & enable_mask == ((8 if a else 0) | (0x100 if b else 0))


def enable_write(start, enabled=0):
    events = writes[start:]
    expected = enabled if enabled else enable_mask << 16
    assert events == [(A, expected)], ("expected one GPIOA write", expected, events)


run("board_init")
off()
assert read(TIM+0x28)==4799 and read(TIM+0x2c)==9999
if single:
    assert read(A)&0xfffff == 0x43333
    assert not (read(A+4)&3 or read(B)&0x33)
else:
    assert (read(A)&0xf0ff)==0x3033 and (read(A+4)&15)==3 and (read(B)&0xff)==0x33
for port, pin in retired.items():
    assert (read(port) >> (4*pin)) & 15 == 4
assert [(p,v) for p,v in writes if p == A and (v | v>>16)&enable_mask] == [(A,enable_mask<<16)]
assert read(0x4001000c)>>12 & 15 == 1  # EXTI7 routes to port B
state, reply = 0x20004000, 0x20004100


def advance(op=0, seq=0, a=0, b=0):
    start = len(writes)
    write(sp, a | (b<<8))
    run("advance", reply, state, op, seq)
    status = arm.mem_read(reply,1)[0]
    if op or status == 3:
        enable_write(start)
    return status


assert advance(3)==0
seq=0
for a in (range(1,9) if single else range(5)):
    for b in ((0,) if single else (0,5,6,7,8)):
        if not (a or b):
            continue
        seq+=1
        assert advance(1,seq,a,b)==1
        off()
        for tick in (10,11,21,22,222,223):
            write(TIM+0x24,tick)
            start = len(writes)
            assert advance()==(2 if tick==223 else 1)
            if tick == 22:
                enable_write(start, (8 if a else 0) | (0x100 if b else 0))
            elif tick == 11:
                if single:
                    value = a-1
                    assert writes[start:] == [(A, ((7-value)<<16) | value)], "expected PA2..0 = slot-1"
                else:
                    assert all(v & ~0x00030003 == 0 for _,v in writes[start:]), "address bits only"
            else:
                assert len(writes) == start, "unexpected output during wait"
            if tick<22:
                off()
            else:
                selected(a, b)
            if tick>=11:
                assert output[A]&address_mask == (max(0,a-1))
                assert output[B]&3 == (max(0,b-5))
        assert advance(2)==0
        off()
assert seq == (8 if single else 24)
if single:
    for a,b in ((0,0),(1,5),(0,5),(8,1),(9,0),(255,0)):
        seq+=1
        assert advance(1,seq,a,b)==0
        off()
        assert run("board_arm")==1
        assert run("board_address",a,b)==0
        assert run("board_enable",a,b)==0
        off()
for stage in (0,11,22,223):
    seq+=1
    assert advance(1,seq,8 if single else 4,0 if single else 8)==1
    for t in (11,22,223):
        if stage>=t:
            write(TIM+0x24,t)
            advance()
    assert advance(2)==0
    off()
    write(TIM+0x24,300)
    assert advance()==0
    off()

assert advance(1,seq+1,1,0 if single else 5)==1
for t in (11,22,223):
    write(TIM+0x24,t)
    advance()
selected(1, 0 if single else 5)
write(TIM+0x10,1)
start = len(writes)
run("TIM2_IRQHandler")
enable_write(start)
off()
start = len(writes)
assert run("board_enable",1,0 if single else 5)==0
enable_write(start)
off()
assert advance()==3 and advance(3)==3
assert advance(4)==0
assert advance(1,1,3,0 if single else 7)==1
write(TIM+0x24,11)
advance()
write(TIM+0x24,22)
write(TIM+0x10,1)
assert advance()==3
off()
print("ARM image 8TO1 PA3, 8 routes" if single else "ARM image 2EN PA3/PA8, 24 routes",
      "GPIO setup, timing, four OFF phases, timeout ISR and pending fault OK")
