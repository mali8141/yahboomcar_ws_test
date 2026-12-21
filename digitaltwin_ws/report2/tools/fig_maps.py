import matplotlib; matplotlib.use('Agg')
import matplotlib.pyplot as plt
from matplotlib.patches import Patch
from PIL import Image
fig,ax=plt.subplots(2,2,figsize=(9,9.4))
items=[('out/gt.png','(a) Ground truth from the world file'),('out/overlay_slamtoolbox.png','(b) slam_toolbox (LiDAR)'),
       ('out/overlay_rtab_cam_lidar.png','(c) RTAB-Map camera + LiDAR'),('out/overlay_rtab_cam_only.png','(d) RTAB-Map camera only')]
for a,(f,t) in zip(ax.flat,items):
    a.imshow(Image.open(f),extent=(-10.5,10.5,-10.5,10.5),interpolation='nearest')
    a.set_title(t,fontsize=11); a.set_xticks([-10,-5,0,5,10]); a.set_yticks([-10,-5,0,5,10]); a.tick_params(labelsize=8)
ax[1,0].set_xlabel('x [m]'); ax[1,1].set_xlabel('x [m]'); ax[0,0].set_ylabel('y [m]'); ax[1,0].set_ylabel('y [m]')
ax[1,0].annotate('room rotated by 9.5°',xy=(-7.5,8.3),xytext=(-9.7,2.4),fontsize=9,color='#b00000',
                 bbox=dict(boxstyle='round,pad=0.2',fc='white',ec='none'),arrowprops=dict(arrowstyle='->',color='#b00000'))
fig.legend(handles=[Patch(color=(120/255,170/255,1),label='True obstacle surface'),Patch(color='black',label='Mapped obstacle'),
                    Patch(color=(0,140/255,60/255),label='Mapped and true (same cell)'),Patch(facecolor='white',edgecolor='gray',label='Mapped free'),
                    Patch(color=(235/255,)*3,label='Unknown / not evaluated')],loc='lower center',ncol=3,fontsize=9,frameon=False)
plt.tight_layout(rect=(0,0.06,1,1))
plt.savefig('/home/claude/thesis/figures/map_eval.png',dpi=170)
