"""Unicode 17.0.0 properties. Run scripts/generate_ucd.py.

Each word stores width in bits 0..1, grapheme break in 2..5 and Indic
conjunct break in 6..7. Bits 8..12 flag extended pictographs, emoji
modifiers, variation bases, bidi controls and ambiguous width.
"""

from __future__ import annotations

PACKED = (
    "c-rk<1)t<J6n`xnSYQ{*!2k!l&^zEb91b|_aQDI8-Q9J*Vc^FHqEnf8nzpIG{(mEFlk{0$q!Bm_$q_&ZC&3mFI2lfXZ8#N9g"
    "VSLLcHs;-6CyYZ4#3&TXN_}U0q4Sba6TM_3(_kW!XE6yMQ}01a0m`3S1w6Dm%?Rm1TKf8a0OfmSHabj$2AGp*CwCq;Ci?Lj="
    "_y^6Wk2P;TE_RZu53_JKQ1RL}je0y))I_U2u2ueGl9V_vQM{aDV#!06Yi}!Nc$fJPMD&<M0GL2~WY(u!LveS$GbfhZo>QA)X"
    "B{Iftx@mz688z^lpkYsu&J+WLG0-t<7*TS-c9!#kQg?>fbQFZsL=AHavg)sMLUA1AzilKg%OpTXzJ?-%f;5cVth8oq&V;XC*"
    "qet;k0C-@nDNv{8z;<p*(OoSP~qYP%Q{{sjF0)apv5C{YUfj}S-2n1rX_yhigzbrrrO&cc=GsfR2gPH4pM}zJ3drNyyMv!4E"
    "01jKie-$tk>@-G_N)+(lQ9!c)$-PB>C4>GyPfw(wQ4SGFXZ#hGE(;k6vH0hUl$#N0!bFCUk><WiqmF~fcm)(WnJJB|^o<Qs$"
    "!8vj8r~lhmtqbEZO&73a0AeZ!;5Ch0Lr<~`2FUusAqJNzrEWGVlrscH_<%(fIIINdmP-kPinW@!;pD-N>jDOJ?Tmy*peSVw%"
    "1sKy_MR7@f5?L#7EBH{g%#`$@kjitxNw{O|IRSID3stqS%3|l{c)Px0YO-LZv0cGX0jNA*aQ>o*UHoG=GjS{sYaqm_o2A`FZ"
    "|>Tq4Eq(wb-alx_U4HcvOD=Bj_+HqPsxw|qH|H!pwe>G-z)Kzkl2Hmlk{qs65EG9KM>fb6&9p7^J^CvdZW(cik-e_*lyzUzn"
    "?_e}b6{=cw`E-0mzr}@$U%HXpD$=}O0h^5xbR~nDjtQ>Z=|2F&|6>NZ7>+jU+!R$|qt-d4fxcpxUo`-QO+W!*v9qoUN`gik3"
    "yoC5NBX-WUyjSgyn?sJZW;(&1I354?ygX$7>r+L!PnULSZ}-TxukzM>dv7NC(D$kptPh=xX>xtZd9_s~`dBPhiqQONuz4;!_"
    ")yeZ8bO{ie`G1^Xe#bc!8;upIgSntW19hv?{^Sm?rldobXSAwOH<TaA7EGYAAO5AHuQ9})|{?CoTfFVZflF#b9ZKyzkGQUIz"
    "!(ObA8#d(5_>49Si;4=vBw6ZL!~J)fr-q2MrS62zk4WTD+^N{Y^V7JKGxD*mMMi{td9)$L^>6GifL*<8*Hc+8qDDTXa*qq+H"
    "G@N^EN3qB)1=_eqqiO?20jsMcjvU8CQxUw3xv!xZ18tF;o;!F)!SHW_KR0}=d}&2Ng7SqJP21R#%K--TV+*)9<9^N++iLBu$"
    "+n^ch>n~B9eSDl|`p0NZijk=G9Vjs@b+U8D0Rv9jom^SW7EoqwPjhW^Rh#}qQSLmO#;9!qWtQ^*{H1}B$b<>U{>LROM$UcFe"
    "m1df`q0@_vgUFGqNJ~vrN!D)R%jOnF{dtL&AyFBU&}`u(gb>ShU#Q_L*V;)nlp-v?dGACfB%x>mShO%_ZtU=_-@5h#B{f8yy"
    "yYBL#9e60zlFl9zJztj1McNZ>Jw70KsJb!T3$vQ5qv)3YVgI~f?pzeEs~W6JQV-4$Ul<zl40Z{qj8buBC^R#P%?Kkr&ph@Ky"
    "ML_Y$#_Or@9u>AWHdY^tNfJNIDaIK}d4Gl23lOe2%OfcCkKRrxcQ+7MtA<nZ|Rf1<PQ(0>`zkY$768&UNBQrx8A#kcd`cOdT"
    "A{wCZgErChCAMu!dVPOK(Fus%0<4H5Ue&<$0*59n!q1Ox)dNKI5ebANv@cMAw>pkAzg;gf&Fuyp9#zMF#gFCj68BjM;Qu<*E"
    "3w5hhzAGdVI?H|S`AGv>KU@|75&7&a@h)I=<!>{2XTxKq{(e@of`?<;*iL`dV2%Gycww{%^qqQ;O64bS&W_>)g)xIcS+}PGR"
    "sXudEoWG<Wo9}bQJ9VBwTxpdr+f0J&8G&J~C3Bp%dn9>I?Xxg+a~Z1fZ(of{jFZh7YD)q#XY%^2qHm_2^smlI5q(>8TSNFqJ"
    "%6Gve`9VfG1s-Bj=}L-z<3xB<6%6Ehw(5T#>03R5947xj5n@$C=WmJOzrDxt49{Gx?A@Vk9i-Hm_Lc|KQD3?qo)yN?+(jGDb"
    "$JI-Z--WM^aS6&ICq)_b0u75)5npf_i^ffwV3X0_Q#<P>Zvw>!2*y_yhayH|jW=`lF!K8L2oTrQ4C7U5vEFT#mrJNJmi)(!t"
    "WzC53bL7jehCKX<(v0k!5w+WPL-v3BJ5`p#ZS9e%GvefZqvMz<>YvQ)R(?tZJ*xU}&fcaY0s?JgAADBXQwr(1qMTsmUE!Z?n"
    "lUB2bKiS>p0cCELpYWY9ze1BlJ|1-b;x48ei`<_=tES(I>WMY~#66D`Lcd%g^lXsLAXNtt!jJowM*mU%>5Y0Z2_Y%~bS07pq"
    "m3@B9?azXHa!lPn^ByP`c1mlqoA&r~{d6s#8h3M?8jq%(zA^958@3h?TE~#y|Hw7em9}0S)O`EH@53n9)Yo;}IQ^hSxaK6j&"
    "BnKq;@bMx^~1HX`!T=Mq^Xoxme9u};hVyJ4)(qF@SWxGY9Xv$g%TOs+XcC=!);xc;lGzMy}^jJHJ<s_dvtwrfp%4{{eeh`ud"
    "x(5jYnj!2!v}df0plJhZU5X?%uBU4zND%>Gk^}GVGLq_BuKM(MG+9Z?U435Qrh<(INN<)CZys9Nqki>nI?`?!C%aPWB7E_Zq"
    "H**q%FP|J&ydA&4Q*bjJM(&~gw{hG_+j!0Y}^Wi&LUzdRKaC0J@85LhC#)3d?)x2M*J>jTx(N2@~k>gnX|N`328W~n|XL7h~"
    "Q7s>(Kzisbui~8=e{5O~HT|Ucg)CjFz){MJGV;i68TB}n>^G)gf0|GHV>%lrGmg}g0v;maDd`cQ>)j!(8_}gd5C!(c(AmTa2"
    ";+TqrOh<XFvJf_{_?4jUDBBgL>E1GZ?`gA0U<zlummmzXZxxPIbbK6y>If4XOY*+)(DtJe=N{KAB$FJ;f5Du-^!y;S@@$TYh"
    "szO~K~ku?lg@&y<RCIMxrT&6?;y3PVLTR`=I5r=73r1HM7Y=*8LINlLy$5~GfHzk<=6fV3z+5ObcZ;`H6Wvl@hwP=2-2*jV-"
    "KO4K9OkelahGE@o9Q{BSz~ZEaciADx}>)UNqEFIJ;lhORGUmOZ85nxlSd9W>+ASm9?fOg;!|MJqftynQ0=1RM``WHeGfmUG<"
    ")qT0`sY9y7N@n}bOW$q}Vo)utnAh%W(nO2u+pu<VVlxmpu3X?$YsvpK<`{>JW?97AiryU^#}{%+^_Rnl^iZ#Dh+J>2}Fcdzb"
    "#6*1=Wwb%S<ZQt7bXKCBGEo}&%yDY4W_c!0e0}niAec=4K+0Ox6?+3lx0CeQoojE9C(%3~HEa>I^JYpC~%K!fX3#-el"
)
