"""Reader for the object tree inside a Steinberg .npr / .cpr file (RIFF "NUND", big endian)."""
import struct
def u32(d,i): return struct.unpack_from('>I',d,i)[0]
class Node:
    def __init__(s,cls,tag,start,size): s.cls,s.tag,s.start,s.size,s.ch=cls,tag,start,size,[]; s.end=start+size; s.parent=None
def load(p):
    d=open(p,'rb').read()
    i=12
    arch=None; prev=None
    while i<len(d)-8:
        t=d[i:i+4]
        if t==b'RIFF': i+=12; continue
        n=u32(d,i+4)
        if t==b'ROOT': prev=d[i+12:i+8+n].split(b'\0')[0]
        if t==b'ARCH' and prev and prev.startswith(b'Arrangement'): arch=(i+8,n); break
        i+=8+n
    A,N=arch; E=A+N
    classes={}; nodes=[]
    j=A
    while j<E-8:
        v=u32(d,j)
        if v==0xffffffff:
            L=u32(d,j+4)
            if 2<=L<64 and d[j+8+L-1]==0 and d[j+8:j+8+L-1].replace(b'_',b'').isalnum():
                name=d[j+8:j+8+L-1].decode(); s=j+8+L+2; size=u32(d,s)
                if s+4+size<=E:
                    classes[j-A]=name; nodes.append(Node(name,j,s+4,size)); j=s+4; continue
        elif v==0xfffffffe:
            L=u32(d,j+4)
            if 2<=L<64 and d[j+8+L-1]==0:
                if j>A: classes[j-A]=d[j+8:j+8+L-1].decode()
                j+=8+L+2; continue
        elif v&0x80000000 and (v&0x7fffffff) in classes:
            size=u32(d,j+4)
            if j+8+size<=E:
                nodes.append(Node(classes[v&0x7fffffff],j,j+8,size)); j+=8; continue
        j+=1
    root=Node('ARCH',A,A,N); st=[root]
    for nd in nodes:
        while not (nd.tag>=st[-1].start and nd.end<=st[-1].end): st.pop()
        nd.parent=st[-1]; st[-1].ch.append(nd); st.append(nd)
    return d,A,root,nodes
